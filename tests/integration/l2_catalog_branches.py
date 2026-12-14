"""Exercise partial route admission with real loopback gateways and held upstreams."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
from threading import Event

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from s5_catalog_epoch import Pagination
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


class Peer(DocumentsHandler):
    @classmethod
    def reset(cls):
        cls.calls, cls.lists = [], []
        cls.held, cls.allow, cls.released = Event(), Event(), Event()
        cls.hold = cls.mutate = None

    def dispatch(self, request):
        identity, method = request["id"], request["method"]
        (self.lists if method == "tools/list" else self.calls).append(identity)
        if self.hold == (identity, method):
            self.held.set()
            assert self.allow.wait(6)
        try:
            if self.mutate and method == "tools/list":
                self.reply(identity, result={"tools": [{"name": "search", "description": "changed",
                                                       "inputSchema": {"type": "object"}}]})
            else:
                super().dispatch(request)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if self.hold == (identity, method):
                self.released.set()


class Left(Peer):
    pass


class Right(Peer):
    pass


def catalog(port, identity, token=TOKEN):
    return exchange(port, message("tools/list", identity), {"Authorization": "Bearer " + token})


def call(port, identity, route, token=TOKEN):
    wire = message("tools/call", identity, name=route + "__search", arguments={"query": "闸门"})
    return exchange(port, wire, {"Authorization": "Bearer " + token})


def checked_catalog(reply, expected):
    status, body = reply
    assert status == 200 and [item["name"] for item in body["result"]["tools"]] == expected, reply


def drained(port):
    fields = ("mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests", "mcpguard_upstream_requests",
              "mcpguard_pin_worker_pending")
    def snapshot():
        state = metrics(port)
        return state if all(not state[key] for key in fields) else None

    return wait(snapshot)


def open_catalog(client, identity, token=TOKEN):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/list", "Authorization": "Bearer " + token}
    client.request("POST", "/mcp", json.dumps(message("tools/list", identity)), headers)


def launch_env(routes, queue=1, queue_ms=2000, global_limit=2):
    return {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_TOKEN": TOKEN,
            "MCPGUARD_METRICS": "on", "MCPGUARD_QUEUE_POLICY": "branch", "MCPGUARD_MAX_QUEUE": str(queue),
            "MCPGUARD_MAX_ACTIVE": str(global_limit), "MCPGUARD_QUEUE_MS": str(queue_ms)}


def partial(binary, root, routes, end):
    Left.reset()
    Right.reset()
    Left.hold = ("holder", "tools/call")
    env = launch_env(routes, queue_ms=250 if end == "timeout" else 2000)
    if end == "cancel":
        Right.hold = ("catalog", "tools/list")
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(2) as pool:
        holder = pool.submit(call, port, "holder", "left")
        try:
            assert Left.held.wait(3)
            if end == "cancel":
                with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                    open_catalog(client, "catalog")
                    assert Right.held.wait(3) and Left.lists == []
                    client.sock.shutdown(socket.SHUT_RDWR)
                wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 0)
                assert metrics(port)["mcpguard_proxy_queue_cancelled_total"] == 1
                Right.allow.set()
                assert Right.released.wait(2)
            else:
                listed = pool.submit(catalog, port, "catalog")
                wait(lambda: Right.lists == ["catalog"] and metrics(port)["mcpguard_proxy_active_requests"] == 1)
                assert not listed.done() and Left.lists == []
                assert metrics(port)["mcpguard_proxy_queued_requests"] == 1
                if end == "timeout":
                    status, body = listed.result(timeout=2)
                    assert status == 503 and body["error"]["message"] == "Gateway queue wait exceeded"
                else:
                    assert catalog(port, "queue-full")[0] == 503
            status, body = call(port, "peer", "right")
            assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
            assert not holder.done() and Left.lists == []
        finally:
            Left.allow.set()
            Right.allow.set()
        assert holder.result(timeout=3)[0] == 200
        if end == "complete":
            checked_catalog(listed.result(timeout=3), ["left__search", "right__search"])
        state = drained(port)
        assert state["mcpguard_proxy_active_peak"] == 2 and state["mcpguard_proxy_queued_peak"] == 1
        assert state["mcpguard_proxy_admitted_total"] == 3
        assert Right.lists == ["catalog"] and Right.calls == ["peer"]
        assert Left.lists == (["catalog"] if end == "complete" else [])
        write(root / f"{end}-metrics.json", state)
    return {"terminal": end, "left_lists": Left.lists, "right_lists": Right.lists, "fast_tool_before_holder_release": True}


def overlap(binary, root, routes):
    Left.reset()
    Right.reset()
    Left.hold = ("holder", "tools/call")
    Right.hold = ("older", "tools/list")
    env = launch_env(routes, queue=3)
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(3) as pool:
        holder = pool.submit(call, port, "holder", "left")
        try:
            assert Left.held.wait(3)
            older = pool.submit(catalog, port, "older")
            assert Right.held.wait(3)
            newer = pool.submit(catalog, port, "newer")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 2)
            assert Right.lists == ["older"] and Left.lists == []
            Left.allow.set()
            assert holder.result(timeout=3)[0] == 200
            wait(lambda: Left.lists == ["older", "newer"])
            assert Right.lists == ["older"] and not older.done() and not newer.done()
        finally:
            Left.allow.set()
            Right.allow.set()
        for result in (older, newer):
            checked_catalog(result.result(timeout=3), ["left__search", "right__search"])
        assert Right.lists == Left.lists == ["older", "newer"]
        state = drained(port)
        assert state["mcpguard_proxy_admitted_total"] == 3 and state["mcpguard_proxy_active_peak"] == 2
        write(root / "overlap-metrics.json", state)
    return {"left_order": Left.lists, "right_order": Right.lists, "admitted_requests": 3}


def protected(binary, root, native, bindings):
    Left.reset()
    Right.reset()
    routes, candidate, policy = (root / name for name in ("secure.json", "next.json", "policy.json"))
    database = native / "pins.sqlite"
    config = {"schema_version": 2, "config_version": "initial", "upstreams": bindings,
              "authorization": {"authorization_generation": "initial", "tenant_limits": {"shared": 1}, "principals": [
                  principal("holder", "separate", ALPHA, ["left__search", "right__search"], False),
                  {**principal("scoped", "shared", BETA, ["right__search"], False), "max_outstanding": 1},
                  principal("sibling", "shared", ROTATED, ["right__search"], False)]}}
    write(routes, config)
    replacement = deepcopy(config)
    replacement["config_version"] = replacement["authorization"]["authorization_generation"] = "revoke-scoped"
    replacement["authorization"]["principals"].pop(1)
    write(candidate, replacement)
    write(policy, {"rules": []})
    env = {**launch_env(routes, queue=3), "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(policy),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(native / "state.sqlite"),
           "MCPGUARD_BASELINES": str(database)}
    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(2) as pool:
        checked_catalog(catalog(port, "enroll", ALPHA), [])
        for name in ("left__search", "right__search"):
            approval(str(binary), database, name, pins(database, "@registry/" + name, 0)[1])
        checked_catalog(catalog(port, "visibility", BETA), ["right__search"])
        Left.hold = ("holder", "tools/call")
        holder = pool.submit(call, port, "holder", "left", ALPHA)
        try:
            assert Left.held.wait(3)
            restricted = pool.submit(catalog, port, "pending", BETA)
            wait(lambda: "pending" in Right.lists and metrics(port)["mcpguard_proxy_active_requests"] == 1)
            assert call(port, "over-principal", "right", BETA)[0] == 503
            assert call(port, "over-tenant", "right", ROTATED)[0] == 503
            assert Right.calls == []
            change(port, pid, signal.SIGHUP, "published")
            status, body = restricted.result(timeout=2)
            assert status == 403 and body["error"]["data"]["reason"] == "principal_authorization_revoked"
            assert catalog(port, "stale", BETA)[0] == 401
            assert call(port, "released", "right", ROTATED)[0] == 200
            assert Right.calls == ["released"]
        finally:
            Left.allow.set()
        assert holder.result(timeout=2)[0] == 200
        Right.mutate = True
        checked_catalog(catalog(port, "quarantine", ALPHA), ["left__search"])
        state = drained(port)
        assert "pending" not in Left.lists
        assert state['mcpguard_response_reason_total{reason="gateway_principal_limit"}'] == 1
        assert state['mcpguard_response_reason_total{reason="gateway_tenant_limit"}'] == 1
        write(root / "secure-metrics.json", state)
    return {"scoped_visibility": True, "pending_revocation_http": status, "denied_business_dispatches": 0,
            "changed_fingerprint_excluded": True, "principal_and_tenant_limits_enforced": True}


def held_approval(binary, root, native, gate, end):
    Left.reset()
    Right.reset()
    Left.hold = ("hold-preflight", "tools/list")
    fifo = native / (end + ".fifo")
    os.mkfifo(fifo)
    database = native / (end + "-pins.sqlite")
    env = {**launch_env(root / "routes.json", queue_ms=300 if end == "timeout" else 2500),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(root / "policy.json"),
           "MCPGUARD_BASELINES": str(database)}
    with gateway_process(str(binary), env=env) as port:
        checked_catalog(catalog(port, "enroll"), [])
        for name in ("left__search", "right__search"):
            approval(str(binary), database, name, pins(database, "@registry/" + name, 0)[1])
    Right.lists.clear()
    Left.lists.clear()
    env.update(LD_PRELOAD=preload(str(binary), str(gate)), MCPGUARD_TEST_SQLITE_GATE=str(fifo))
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as pool:
        holder = pool.submit(call, port, "hold-preflight", "left")
        try:
            assert Left.held.wait(3)
            with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as client:
                open_catalog(client, "partial-held")
                fd = acquire_gate(fifo)
                try:
                    current = metrics(port)
                    assert current["mcpguard_proxy_active_requests"] == 2
                    assert current["mcpguard_proxy_queued_requests"] == 1
                    assert current["mcpguard_pin_worker_pending"] == 1
                    if end == "cancel":
                        client.sock.shutdown(socket.SHUT_RDWR)
                        client.close()
                    else:
                        with closing(client.getresponse()) as response:
                            assert response.status == 503
                            assert json.loads(response.read())["error"]["message"] == "Gateway queue wait exceeded"
                    wait(lambda: metrics(port)["mcpguard_proxy_active_requests"] == 1)
                    assert metrics(port)["mcpguard_pin_worker_pending"] == 1
                    assert metrics(port)["mcpguard_proxy_queued_requests"] == 0
                finally:
                    os.close(fd)
                wait(lambda: metrics(port)["mcpguard_pin_worker_pending"] == 0)
                assert Right.lists == ["partial-held"] and Left.lists == ["hold-preflight"]
        finally:
            Left.allow.set()
        assert holder.result(timeout=2)[0] == 200
        checked_catalog(catalog(port, "recovered"), ["left__search", "right__search"])
        assert "partial-held" not in Left.lists
        state = drained(port)
        assert state["mcpguard_proxy_admitted_total"] == 3
        write(root / f"approval-{end}-metrics.json", state)
    return {"terminal": end, "late_waiting_route_dispatches": 0, "recovered_catalog": True}


def paginated(binary, root, native, left):
    Left.reset()
    Left.hold = ("holder", "tools/call")
    Pagination.second_page.clear()
    Pagination.release.clear()
    with documents_server(Pagination) as right:
        def config(version, last_tool):
            return {"schema_version": 2, "config_version": version, "catalog_version": version, "upstreams": [
                entry("left", left, max_active=1), {"id": "right", "protocol": VERSION, "port": right,
                                                    "tools": ["first", last_tool], "max_active": 1}]}

        routes, candidate = root / "paginated.json", root / "paginated-next.json"
        write(routes, config("initial", "old"))
        write(candidate, config("replacement", "new"))
        env = {**launch_env(routes, queue=2), "MCPGUARD_CATALOG_PAGES": "2", "MCPGUARD_ROUTE_RELOAD": str(candidate),
               "MCPGUARD_ROUTE_STATE": str(native / "paged.sqlite")}
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(2) as pool:
            holder = pool.submit(call, port, "holder", "left")
            try:
                assert Left.held.wait(3)
                listed = pool.submit(catalog, port, "old-list")
                assert Pagination.second_page.wait(3) and Left.lists == []
                change(port, pid, signal.SIGHUP, "published")
                Left.allow.set()
                assert holder.result(timeout=3)[0] == 200
                wait(lambda: Left.lists == ["old-list"])
                assert not listed.done()
            finally:
                Left.allow.set()
                Pagination.release.set()
            checked_catalog(listed.result(timeout=3), ["left__search", "right__first", "right__old"])
            checked_catalog(catalog(port, "next-list"), ["left__search", "right__first", "right__new"])
            write(root / "paged-metrics.json", drained(port))
    return {"published_while_second_page_held": True, "old_snapshot_preserved": True, "new_snapshot_visible": True}


def verify(binary, root, native, gate):
    with documents_server(Left) as left, documents_server(Right) as right:
        routes = root / "routes.json"
        bindings = [entry("left", left, max_active=1), entry("right", right, max_active=1)]
        write(routes, {"schema_version": 2, "config_version": "initial", "upstreams": bindings})
        report = {"partial": [partial(binary, root, routes, end) for end in ("complete", "timeout", "cancel")],
                  "overlap": overlap(binary, root, routes), "security": protected(binary, root, native, bindings),
                  "pagination": paginated(binary, root, native, left)}
        if gate:
            report["held_approval"] = [held_approval(binary, root, native, gate, end) for end in ("cancel", "timeout")]
    write(root / "report.json", report)
    write(root / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "gate_sha256": digest(gate) if gate else None,
        "sha256": {p.name: digest(p) for p in root.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--gate", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l2-branch-") as tmp:
        directory = Path(tmp)
        output = args.output or directory / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, directory, args.gate.resolve(strict=True) if args.gate else None)
