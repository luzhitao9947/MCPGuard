"""Exercise committed route snapshots through real HTTP and SQLite."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import threading
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from agents.deterministic import VERSION, message
from u1_capacity import metrics
from u3_config import rejected
from u3_multitool import MultiDocuments, approval, multi_entry, reset
from u3_registry import TOKEN, pins


class HeldCatalog(MultiDocuments):
    hold_listing = threading.Event()
    listing_entered = threading.Event()
    finish_listing = threading.Event()

    def reply(self, *args, **kwargs):
        if "tools" in (kwargs.get("result") or {}) and self.hold_listing.is_set():
            self.hold_listing.clear()
            self.listing_entered.set()
            self.finish_listing.wait(3)
        return super().reply(*args, **kwargs)


def reset_catalog():
    reset()
    HeldCatalog.listed = 0
    HeldCatalog.state = "normal"
    HeldCatalog.hold_listing.clear()
    HeldCatalog.listing_entered.clear()
    HeldCatalog.finish_listing.clear()


def write_version(path, version, *upstreams):
    replacement = path.with_suffix(".tmp")
    replacement.write_text(json.dumps({"schema_version": 2, "config_version": version,
                                       "upstreams": upstreams}), encoding="utf-8")
    replacement.replace(path)


def rpc(port, method="tools/list", value="normal", token=None, trace_id=None):
    params = {"name": "reader__search", "arguments": {"query": value}} if method == "tools/call" else {}
    request = message(method, value, **params)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": method, "Connection": "close"}
    if params:
        headers["Mcp-Name"] = params["name"]
    if token:
        headers["Authorization"] = "Bearer " + token
    if trace_id:
        headers["traceparent"] = f"00-{trace_id}-1234567890abcdef-01"
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request("POST", "/mcp", json.dumps(request), headers)
        reply = conn.getresponse()
        raw = reply.read()
        body = json.loads(raw) if raw else None
        if body:
            assert body["id"] == value
        return reply.status, reply.getheader("Mcpguard-Config-Version"), body


def wait_for(check):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for gateway state")


def state(path):
    with sqlite3.connect(path, timeout=0) as db:
        values = db.execute("SELECT active,previous FROM route_snapshot_v1 WHERE id=1").fetchone()
    return tuple(json.loads(doc)["config_version"] if doc else None for doc in values)


def change(port, pid, action, outcome):
    key = f'mcpguard_route_snapshot_total{{outcome="{outcome}"}}'
    before = metrics(port)[key]
    os.kill(pid, action)
    wait_for(lambda: metrics(port)[key] == before + 1)


def fixture(root, upstream):
    startup, candidate, database = (root / name for name in ("startup.json", "candidate.json", "route.sqlite"))
    write_version(startup, "A", multi_entry(upstream, max_active=1, catalog_cache_ms=10000))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(startup),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_METRICS": "on", "MCPGUARD_MAX_QUEUE": "2", "MCPGUARD_QUEUE_MS": "4500"}
    return candidate, database, env


def data_plane(binary, root, upstream):
    reset_catalog()
    candidate, database, env = fixture(root, upstream)
    original = multi_entry(upstream, max_active=1, catalog_cache_ms=10000)
    proposed = multi_entry(upstream, max_active=2, catalog_cache_ms=0)
    trace_file = root / "trace.jsonl"
    env["MCPGUARD_TRACE_LOG"] = str(trace_file)
    old_trace, new_trace = "1" * 32, "2" * 32
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert state(database) == ("A", None)
        assert rpc(port)[:2] == rpc(port)[:2] == (200, "A")
        assert HeldCatalog.listed == 1
        write_version(candidate, "B", proposed)
        with sqlite3.connect(database, timeout=0) as lock:
            # An existing reader lets UPDATE write in the transaction but blocks its commit.
            lock.execute("BEGIN")
            lock.execute("SELECT active FROM route_snapshot_v1").fetchone()
            change(port, pid, signal.SIGHUP, "rejected")
            assert rpc(port, "tools/call")[:2] == (200, "A")
            assert state(database) == ("A", None)
        with ThreadPoolExecutor(2) as pool:
            held = pool.submit(rpc, port, "tools/call", "held", trace_id=old_trace)
            try:
                assert HeldCatalog.entered.wait(1.2)
                queued = pool.submit(rpc, port, "tools/call", "queued")
                wait_for(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
                change(port, pid, signal.SIGHUP, "published")
                assert state(database) == ("B", "A")
                assert queued.result(timeout=1.2)[:2] == (200, "A")
                assert not held.done()
                assert rpc(port, "tools/call", "new", trace_id=new_trace)[:2] == (200, "B")
            finally:
                HeldCatalog.release.set()
            assert held.result()[:2] == (200, "A")
        assert rpc(port)[:2] == rpc(port)[:2] == (200, "B")
        assert HeldCatalog.listed == 3
        for version, bad in (("B", original), ("A", proposed),
                             ("invalid", {**proposed, "max_active": 65}),
                             ("reorder", {**proposed, "tools": ["summary", "search"]}),
                             ("rebind", {**proposed, "port": upstream - 1})):
            write_version(candidate, version, bad)
            change(port, pid, signal.SIGHUP, "rejected")
            assert rpc(port, "tools/call")[:2] == (200, "B")
            assert state(database) == ("B", "A")
        candidate.write_bytes(b" " * 4097)
        change(port, pid, signal.SIGHUP, "rejected")
        assert state(database) == ("B", "A")
        candidate.unlink()
        os.mkfifo(candidate)
        change(port, pid, signal.SIGHUP, "rejected")
        assert state(database) == ("B", "A")

    rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    for trace_id, version in ((old_trace, "A"), (new_trace, "B")):
        spans = [row for row in rows if row["trace_id"] == trace_id]
        assert {"mcp.gateway.receive", "mcp.upstream.request"} <= {row["event"] for row in spans}
        assert all(row["attributes"]["mcpguard.config.version"] == version for row in spans)

    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert rpc(port)[:2] == (200, "B")
        with sqlite3.connect(database, timeout=0) as lock:
            lock.execute("BEGIN IMMEDIATE")
            change(port, pid, signal.SIGUSR1, "rejected")
            assert rpc(port, "tools/call")[:2] == (200, "B")
            assert state(database) == ("B", "A")
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A", None)
        calls = HeldCatalog.listed
        assert rpc(port)[:2] == rpc(port)[:2] == (200, "A")
        assert HeldCatalog.listed == calls + 1
        change(port, pid, signal.SIGUSR1, "rejected")
        assert state(database) == ("A", None)
    with gateway_process(binary, env=env) as port:
        assert rpc(port)[:2] == (200, "A")

    startup_file = Path(env["MCPGUARD_ROUTE_CONFIG"])
    write_version(startup_file, "different-anchor",
                  {**original, "tools": ["summary", "search"]})
    rejected(binary, env, "0")
    assert state(database) == ("A", None)


def cache_generation(binary, root, upstream):
    reset_catalog()
    root.mkdir()
    candidate, database, env = fixture(root, upstream)
    write_version(Path(env["MCPGUARD_ROUTE_CONFIG"]), "A",
                  multi_entry(upstream, max_active=2, catalog_cache_ms=5000))
    write_version(candidate, "B", multi_entry(upstream, max_active=2, catalog_cache_ms=10000))
    with gateway_process(binary, env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(1) as pool:
        HeldCatalog.hold_listing.set()
        old = pool.submit(rpc, port, "tools/list", "old")
        try:
            assert HeldCatalog.listing_entered.wait(1.2)
            HeldCatalog.state = "changed"
            change(port, pid, signal.SIGHUP, "published")
            assert state(database) == ("B", "A")
            status, version, fresh = rpc(port, "tools/list", "fresh")
            assert (status, version) == (200, "B")
        finally:
            HeldCatalog.finish_listing.set()
        status, version, stale = old.result()
        assert (status, version) == (200, "A")
        assert fresh["result"]["tools"] != stale["result"]["tools"]
        status, version, cached = rpc(port, "tools/list", "cached")
        assert (status, version) == (200, "B")
        assert cached["result"]["tools"] == fresh["result"]["tools"] and HeldCatalog.listed == 2


def protected_calls(binary, root, upstream):
    reset_catalog()
    root.mkdir()
    candidate, database, env = fixture(root, upstream)
    approvals = root / "approvals.sqlite"
    env.update(MCPGUARD_SECURITY="full", MCPGUARD_TOKEN=TOKEN,
               MCPGUARD_BASELINES=str(approvals),
               MCPGUARD_POLICY=str(Path(__file__).resolve().parents[2] / "configs" / "security.json"))
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert rpc(port, token=TOKEN)[2]["result"]["tools"] == []
        current = pins(approvals, "@registry/reader__search", 0)[1]
        unapproved = pins(approvals, "@registry/reader__summary", 0)[1]
        assert current and unapproved
        approval(binary, approvals, "reader__summary", current, False)
        approval(binary, approvals, "reader__search", current)
        assert rpc(port, "tools/call", token=TOKEN)[:2] == (200, "A")
        write_version(candidate, "B", multi_entry(upstream, max_active=2, catalog_cache_ms=100))
        HeldCatalog.hold_listing.set()
        with ThreadPoolExecutor(1) as pool:
            old_call = pool.submit(rpc, port, "tools/call", "preflight", TOKEN)
            try:
                assert HeldCatalog.listing_entered.wait(1.2)
                os.kill(pid, signal.SIGHUP)
                wait_for(lambda: rpc(port, "server/discover", token=TOKEN)[:2] == (200, "B"))
                assert state(database) == ("B", "A")
                assert not old_call.done()
            finally:
                HeldCatalog.finish_listing.set()
            assert old_call.result()[:2] == (200, "A")
        assert rpc(port, "tools/call")[:2] == (401, None)
        assert rpc(port, "tools/call", token=TOKEN)[:2] == (200, "B")
        assert pins(approvals, "@registry/reader__summary", 0) == (None, unapproved)
        assert [tool["name"] for tool in rpc(port, token=TOKEN)[2]["result"]["tools"]] == ["reader__search"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        root = Path(temp)
        data_plane(args.binary, root, upstream)
        cache_generation(args.binary, root / "cache", upstream)
        protected_calls(args.binary, root / "full", upstream)
    print("Concurrent publication, commit contention, compatibility, rollback and restart passed")
