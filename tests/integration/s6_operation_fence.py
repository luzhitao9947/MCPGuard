"""Verify a durable execution fence with an isolated synthetic write server."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
import subprocess
import tempfile
from threading import Event

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, BETA, principal, write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_approval_worker import acquire_gate, preload
from u3_registry import TOKEN, pins, publish
from u9_telemetry_backoff import metrics


class Counter(DocumentsHandler):
    writes = []
    entered, release = Event(), Event()

    def dispatch(self, request):
        identity = request["id"]
        if request["method"] == "tools/list":
            self.reply(identity, result={"tools": [{"name": "append", "inputSchema": {"type": "object",
                "properties": {"value": {"type": "integer"}}, "required": ["value"], "additionalProperties": False}}]})
        else:
            self.writes.append((identity, request["params"]["arguments"]["value"]))
            if identity == "crash":
                self.entered.set()
                self.release.wait(5)
                self.close_connection = True
            elif identity == "lost":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_WR)
            else:
                self.reply(identity, result={"content": []})


@contextmanager
def crashable_gateway(binary, env):
    with subprocess.Popen([str(binary), "0"], stdout=subprocess.PIPE, env=env, text=True) as child:
        try:
            assert select.select([child.stdout], [], [], 20)[0]
            ready = re.fullmatch(r"MCPGuard listening on 127\.0\.0\.1:(\d+)\n", child.stdout.readline())
            assert ready
            yield int(ready[1]), child
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=6)


def verify(binary, output, gate):
    routes, auth, policy, trace = (output / name for name in ("routes.json", "principals.json", "policy.json", "gateway.jsonl"))
    tool = "fixture__append"
    write(policy, {"rules": []})
    write(auth, {"authorization_generation": "fence-auth", "principals": [
        principal("caller-a", "tenant-a", ALPHA, [tool], False),
        principal("caller-b", "tenant-b", BETA, [tool], False),
    ]})
    cancellation = None
    with (tempfile.TemporaryDirectory(prefix="s6-operation-ledger-") as native, documents_server(Counter) as peer):
        database = Path(native) / "pins.sqlite"
        from agents.deterministic import VERSION
        publish(routes, {"id": "fixture", "port": peer, "protocol": VERSION,
                         "tool": {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"}})
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_PRINCIPALS_FILE": str(auth),
               "MCPGUARD_BASELINES": str(database), "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_OPERATION_LEDGER": "on"}

        def rows():
            with closing(sqlite3.connect(database)) as db:
                return db.execute("SELECT operation_key,scope,state FROM operation_ledger_v1 ORDER BY state,operation_key").fetchall()

        def payload(identity, operation, value=1):
            rpc = message("tools/call", identity, name=tool, arguments={"value": value})
            if operation is not None:
                rpc["params"]["_meta"]["io.mcpguard/operationId"] = operation
            return rpc

        def call(port, identity, operation, value=1, token=ALPHA):
            return exchange(port, payload(identity, operation, value), {"Authorization": "Bearer " + token})

        with gateway_process(str(binary), env=env) as port:
            concurrent_start = subprocess.run([str(binary), "0"], env=env, capture_output=True, timeout=20)
            assert concurrent_start.returncode != 0 and b"invalid_security_configuration" in concurrent_start.stderr
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            approval(str(binary), database, tool, pins(database, "@registry/" + tool, 0)[1])
            assert call(port, "missing", None)[0] == 400 and Counter.writes == []
            assert call(port, "lost", "work-a")[0] == 502
            wait(lambda: [row[2] for row in rows()] == [2])
            assert Counter.writes == [("lost", 1)]

        with gateway_process(str(binary), env=env) as port:
            def deny(identity, value, reason):
                status, body = call(port, identity, "work-a", value)
                assert status == 409 and body["error"]["data"]["reason"] == reason, (status, body)

            deny("duplicate-after-restart", 1, "operation_already_recorded")
            deny("changed-arguments", 2, "operation_scope_conflict")
            assert Counter.writes == [("lost", 1)]
            assert call(port, "other-tenant", "work-a", token=BETA)[0] == 200
            with ThreadPoolExecutor(2) as pool:
                requests = [pool.submit(call, port, identity, "work-b") for identity in ("race-a", "race-b")]
                outcomes = sorted(job.result()[0] for job in requests)
            assert outcomes == [200, 409]
            wait(lambda: [row[2] for row in rows()] == [2, 3, 3])
            final = rows()
        assert [identity for identity, _ in Counter.writes][:2] == ["lost", "other-tenant"]
        assert len(Counter.writes) == 3 and Counter.writes[-1][0] in {"race-a", "race-b"}
        with crashable_gateway(binary, env) as (port, child), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(call, port, "crash", "work-crash")
            try:
                assert Counter.entered.wait(3)
                assert [row[2] for row in rows()] == [1, 2, 3, 3]
                child.kill()
                assert child.wait(timeout=5) == -9
                try:
                    pending.result(timeout=3)
                except (HTTPException, OSError):
                    pass
                else:
                    raise AssertionError("Gateway replied despite controlled termination")
            finally:
                Counter.release.set()
        with gateway_process(str(binary), env=env) as port:
            status, body = call(port, "replay-crash", "work-crash")
            assert status == 409 and body["error"]["data"]["reason"] == "operation_already_recorded"
            final = rows()
            assert [row[2] for row in final] == [2, 2, 3, 3]
            assert len(Counter.writes) == 4 and Counter.writes[-1] == ("crash", 1)

        if gate:
            fifo = Path(native) / "ledger.fifo"
            os.mkfifo(fifo)
            paused = {**env, "LD_PRELOAD": preload(str(binary), str(gate)),
                      "MCPGUARD_METRICS": "on", "MCPGUARD_TEST_SQLITE_GATE": str(fifo),
                      "MCPGUARD_TEST_LEDGER_GATE": "1"}
            with gateway_process(str(binary), env=paused) as port:
                with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                    client.request("POST", "/mcp", json.dumps(payload("client-disconnect", "work-cancel")), {
                        "Authorization": "Bearer " + ALPHA, "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION,
                        "Mcp-Method": "tools/call", "Mcp-Name": tool})
                    fd = acquire_gate(fifo)
                    try:
                        assert metrics(port)["mcpguard_proxy_active_requests"] == 1
                        assert [row[2] for row in rows()] == [2, 2, 3, 3]
                        client.sock.shutdown(socket.SHUT_RDWR)
                        client.close()
                        wait(lambda: metrics(port)["mcpguard_proxy_active_requests"] == 0)
                    finally:
                        os.close(fd)
                wait(lambda: metrics(port)["mcpguard_pin_worker_pending"] == 0)
                assert [row[2] for row in rows()] == [2, 2, 3, 3, 5]
                assert call(port, "retry-cancelled", "work-cancel")[0] == 409
                assert len(Counter.writes) == 4
                cancellation = {"durable_state": 5, "dispatches": 0, "repeat_http": 409}

    report = {"gateway_sha256": digest(binary), "replayed_after_restart": False, "different_arguments_rejected": True,
              "namespace_isolated_between_tenants": True, "concurrent_statuses": outcomes,
              "writes": Counter.writes, "durable_states": [row[2] for row in final],
              "interrupted_dispatch_recovered_as_unknown": True, "crash_replay_dispatched": False,
              "simultaneous_ledger_owner_rejected": True, "client_disconnect_before_dispatch": cancellation}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--gate", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s6-fence-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, args.gate)
