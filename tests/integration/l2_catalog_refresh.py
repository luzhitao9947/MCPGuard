"""One cold catalog refresh per eligible route, without sharing private results or preflights."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import socket
import tempfile
from threading import Event

from l2_catalog_branches import Peer, call, catalog, checked_catalog, drained, launch_env, open_catalog
from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from s2_principals import write
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_registry import entry, pins
from u3_policy_snapshot import change
from u9_telemetry_backoff import metrics


class Reader(Peer):
    scope = "public"

    def reply(self, identity, *, result=None, error=None, status=200):
        if identity == "fresh" and self.hold == ("old", "tools/list"):
            self.fresh_ready.set()
            assert self.fresh_release.wait(5)
        if result and "tools" in result:
            result.update(cacheScope=self.scope, ttlMs=3000)
        super().reply(identity, result=result, error=error, status=status)


def queued(port, count):
    wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == count, seconds=2)


def check(reply, identity):
    checked_catalog(reply, ["reader__search"])
    assert reply[1]["id"] == identity


def finish(port):
    end = drained(port)
    assert end['mcpguard_upstream_slots{server="reader"}'] == 0
    return {"discovery": list(Reader.lists), "business": list(Reader.calls),
            "cache_hits": end["mcpguard_catalog_cache_hits_total"], "admitted": end["mcpguard_proxy_admitted_total"]}


def cold(binary, settings, scenario):
    Reader.reset()
    Reader.scope = "private" if scenario == "private" else "public"
    Reader.hold = ("leader", "tools/list")
    env = {**settings, "MCPGUARD_QUEUE_POLICY": "branch" if scenario == "original" else "branch-refresh"}
    if scenario == "timeout":
        env["MCPGUARD_QUEUE_MS"] = "250"
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(2) as pool:
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as leader:
            open_catalog(leader, "leader")
            try:
                assert Reader.held.wait(2)
                follower = pool.submit(catalog, port, "follower")
                if scenario == "original":
                    check(follower.result(2), "follower")
                    assert Reader.lists == ["leader", "follower"]
                else:
                    queued(port, 1)
                    assert Reader.lists == ["leader"]
                if scenario == "timeout":
                    assert follower.result(2)[0] == 503
                elif scenario == "cancel":
                    leader.sock.shutdown(socket.SHUT_RDWR)
                    check(follower.result(2), "follower")
                else:
                    # Even with the only queue slot occupied, spare capacity can serve the call.
                    answer = pool.submit(call, port, "fast", "reader").result(2)
                    assert answer[0] == 200 and answer[1]["id"] == "fast"
                    assert answer[1]["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
            finally:
                Reader.allow.set()
            if scenario != "cancel":
                with leader.getresponse() as response:
                    check((response.status, json.loads(response.read())), "leader")
            if scenario != "timeout":
                check(follower.result(2), "follower")
        assert Reader.released.wait(2)
        check(catalog(port, "after"), "after")
        result = finish(port)
        expected = {"original": (2, 1), "public": (1, 2), "private": (3, 0), "timeout": (1, 1), "cancel": (2, 1)}
        assert (len(Reader.lists), result["cache_hits"]) == expected[scenario], result
        return result


def full(binary, settings, root):
    Reader.reset()
    Reader.scope = "public"
    policy, database = root / "policy.json", root / "pins.sqlite"
    write(policy, {"rules": []})
    env = {**settings, "MCPGUARD_QUEUE_POLICY": "branch-refresh", "MCPGUARD_SECURITY": "full",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database)}
    with gateway_process(str(binary), env=env) as port:
        checked_catalog(catalog(port, "enroll"), [])
    approval(str(binary), database, "reader__search", pins(database, "@registry/reader__search", 0)[1])
    Reader.reset()
    Reader.hold = ("first", "tools/list")
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as pool:
        first = pool.submit(catalog, port, "first")
        try:
            assert Reader.held.wait(2)
            check(catalog(port, "second"), "second")
        finally:
            Reader.allow.set()
        check(first.result(2), "first")
        for identity in ("alpha", "beta"):
            assert call(port, identity, "reader")[0] == 200
        result = finish(port)
        assert Reader.calls == ["alpha", "beta"] and Reader.lists == ["first", "second", "alpha", "beta"]
        assert not result["cache_hits"]
        return result


def reload_during_refresh(binary, settings, root, binding):
    Reader.reset()
    Reader.hold = ("old", "tools/list")
    Reader.fresh_ready, Reader.fresh_release = Event(), Event()
    candidate = root / "reload.json"
    write(candidate, {"schema_version": 2, "config_version": "next", "upstreams": [binding]})
    env = {**settings, "MCPGUARD_QUEUE_POLICY": "branch-refresh", "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_ROUTE_STATE": str(root / "state.sqlite")}
    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(3) as pool:
        old = pool.submit(catalog, port, "old")
        try:
            assert Reader.held.wait(2)
            change(port, pid, signal.SIGHUP, "published")
            fresh = pool.submit(catalog, port, "fresh")
            assert Reader.fresh_ready.wait(2)
            # Completing the old refresh must neither populate nor unlock the new generation.
            Reader.allow.set()
            check(old.result(2), "old")
            after = pool.submit(catalog, port, "after")
            queued(port, 1)
            assert Reader.lists == ["old", "fresh"] and not after.done()
        finally:
            Reader.allow.set()
            Reader.fresh_release.set()
        check(fresh.result(2), "fresh")
        check(after.result(2), "after")
        result = finish(port)
        result["follower_blocked_after_old_release"] = True
        assert Reader.lists == ["old", "fresh"] and result["cache_hits"] == 1
        return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--original-only", action="store_true")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="l2-refresh-") as scratch, documents_server(Reader) as peer:
        root = Path(scratch)
        output = args.output or root / "evidence"
        output.mkdir()
        routes = root / "routes.json"
        binding = entry("reader", peer, max_active=2, catalog_cache_ms=2000)
        write(routes, {"schema_version": 2, "config_version": "initial", "upstreams": [binding]})
        settings = launch_env(routes, queue=1, global_limit=4)
        results = {"original": cold(binary, settings, "original")}
        if not args.original_only:
            for case in ("public", "private", "cancel", "timeout"):
                results[case] = cold(binary, settings, case)
            results["full"] = full(binary, settings, root)
            results["reload"] = reload_during_refresh(binary, settings, root, binding)
        write(output / "report.json", results)
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "test_sha256": digest(Path(__file__)),
              "peer_sha256": digest(Path(__file__).with_name("l2_catalog_branches.py")),
              "sha256": {"report.json": digest(output / "report.json")}})
        print(results)
