"""Distinguish a negative tool response from the independent synthetic side effect."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l7_terminal_writeback import HeldWrite, TOOL
from m4 import env_for
from s2_principals import ALPHA, principal, write
from s7_publication import lease
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


class NegativeResponse(HeldWrite):
    dispatches = []

    def dispatch(self, rpc):
        if rpc["method"] != "tools/call":
            return super().dispatch(rpc)
        identity = rpc["id"]
        self.dispatches.append(identity)
        if identity != "without-effect":
            self.writes.append((identity, rpc["params"]["arguments"]["value"]))
            self.applied.set()
            assert self.release_reply.wait(4)
        self.reply(identity, result={"isError": True, "content": [{"type": "text", "text": "fixture reported failure"}]})


def verify(binary, output, root, peer):
    config, policy, trace = (output / name for name in ("routes.json", "policy.json", "audit.jsonl"))
    db = root / "pins.sqlite"
    write(policy, {"rules": []})
    write(config, {"schema_version": 2, "config_version": "negative-response", "upstreams": [
        entry("writer", peer, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
        "authorization": {"authorization_generation": "active", "principals": [
            principal("caller", "tenant", ALPHA, [TOOL], False)]}})
    with closing(socket.socket()) as reserved:
        reserved.bind(("127.0.0.1", 0))
        admin = reserved.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_ROUTE_CONFIG": str(config), "MCPGUARD_BASELINES": str(db),
           "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(trace),
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "MCPGUARD_INSTANCE_ID": "owner", "MCPGUARD_WRITE_OWNER": "owner",
           "MCPGUARD_ROUTE_RELOAD": str(config), "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite")}
    auth = {"Authorization": "Bearer " + ALPHA}
    traces = {key: uuid4().hex for key in ("after-effect", "repeat", "without-effect", "after-restart")}
    observations, replies = [], {}
    start = monotonic_ns()

    def call(port, identity, operation):
        payload = message("tools/call", identity, name=TOOL, arguments={"value": 1})
        payload["params"]["_meta"]["io.mcpguard/operationId"] = operation
        status, body = exchange(port, payload, {**auth, "traceparent": f"00-{traces[identity]}-1234567890abcdef-01"})
        assert body["jsonrpc"] == "2.0" and body["id"] == identity
        replies[identity] = {"status": status, "body": body, "elapsed_ns": monotonic_ns() - start}
        if status == 200:
            assert "error" not in body and body["result"]["resultType"] == "complete"
            assert body["result"]["isError"] is True
            return status, body["result"]
        return status, body["error"]["data"]["reason"]

    def observe(port, phase):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1)) as observer:
            rows = observer.execute("SELECT operation_key,scope,state FROM operation_ledger_v1 ORDER BY operation_key").fetchall()
        observations.append({"phase": phase, "elapsed_ns": monotonic_ns() - start, "ledger": rows,
                             "pending": {key: value for key, value in metrics(port).items() if key in ZERO_AT_DRAIN},
                             "upstream_requests": list(NegativeResponse.dispatches), "writes": list(NegativeResponse.writes)})
        return rows

    def idle(port):
        current = metrics(port)
        return all(current[key] == 0 for key in ZERO_AT_DRAIN)

    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as executor:
        assert exchange(port, message("tools/list", "enroll"), auth)[0] == 200
        approval(str(binary), db, TOOL, pins(db, "@registry/" + TOOL, 0)[1])
        assert lease(admin, config, "owner") == 204
        pending = executor.submit(call, port, "after-effect", "logical-write")
        try:
            assert NegativeResponse.applied.wait(3)
            [permit] = observe(port, "applied-before-response")
            assert permit[2] == 1 and not pending.done() and NegativeResponse.writes == [("after-effect", 1)]
        finally:
            NegativeResponse.release_reply.set()
        status, negative = pending.result(timeout=3)
        assert status == 200
        wait(lambda: idle(port))
        failed = (permit[0], permit[1], 4)
        assert observe(port, "negative-response-after-application") == [failed]
        assert lease(admin, config, "owner") == 204
        assert call(port, "repeat", "logical-write") == (409, "operation_already_recorded")
        assert NegativeResponse.dispatches == ["after-effect"]
        assert call(port, "without-effect", "independent-no-write") == (200, negative)
        wait(lambda: idle(port))
        final = observe(port, "same-response-without-application")
        assert len(final) == 2 and failed in final and all(row[2] == 4 for row in final)
    with gateway_process(str(binary), env=env) as restarted:
        assert observe(restarted, "recovered-before-client-traffic") == final
        assert lease(admin, config, "owner") == 204
        assert call(restarted, "after-restart", "logical-write") == (409, "operation_already_recorded")
        wait(lambda: idle(restarted))
        assert observe(restarted, "repeat-rejected-after-restart") == final
    assert NegativeResponse.writes == [("after-effect", 1)]
    assert NegativeResponse.dispatches == ["after-effect", "without-effect"]
    rows = list(read_rows([trace]))
    for identity, trace_id in traces.items():
        records = [row for row in rows if row["trace_id"] == trace_id]
        [root_span] = [row for row in records if row["event"] == "mcp.gateway.receive"]
        assert root_span["failed"] and root_span["attributes"]["http.response.status_code"] == replies[identity]["status"]
        upstream = [row for row in records if row["event"] == "mcp.upstream.request"]
        assert upstream[0]["attributes"]["mcp.method"] == "tools/list"
        if identity in NegativeResponse.dispatches:
            assert len(upstream) == 2 and upstream[1]["attributes"]["mcp.method"] == "tools/call"
            assert upstream[1]["attributes"]["mcp.upstream.tool_error"] is True
            assert root_span["attributes"]["mcp.tool.outcome"] == "response_received"
        else:
            assert len(upstream) == 1
    report = {"terminal_states": [row[2] for row in final], "replay_statuses": [replies[key]["status"]
              for key in ("repeat", "after-restart")], "actual_writes": NegativeResponse.writes,
              "actual_dispatches": NegativeResponse.dispatches, "identical_negative_tool_results": True,
              "trace_ids": traces}
    write(output / "report.json", report)
    write(output / "responses.json", replies)
    write(output / "observations.json", observations)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="l7-business-error-") as scratch, documents_server(NegativeResponse) as peer:
        root = Path(scratch)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root, peer)
