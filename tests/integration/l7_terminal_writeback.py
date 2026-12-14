"""Lose the terminal ledger update after a real positive response, then restart and retry."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, principal, write
from s6_operation_fence import Counter
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, require_result
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


TOOL = "writer__append"
FAILURE = "operation_ledger=terminal_persistence_failed"


class HeldWrite(Counter):
    applied, release_reply = Event(), Event()
    writes = []

    def dispatch(self, rpc):
        if rpc["method"] != "tools/call" or rpc["id"] != "first":
            return super().dispatch(rpc)
        self.writes.append((rpc["id"], rpc["params"]["arguments"]["value"]))
        self.applied.set()
        assert self.release_reply.wait(4)
        self.reply(rpc["id"], result={"content": [], "structuredContent": {"accepted": True}})


def verify(binary, native, output, peer):
    db = native / "pins.sqlite"
    routes, policy, trace, errors = (output / name for name in ("routes.json", "policy.json", "audit.jsonl", "gateway.log"))
    write(policy, {"rules": []})
    write(routes, {"schema_version": 2, "config_version": "writeback", "upstreams": [
        entry("writer", peer, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
        "authorization": {"authorization_generation": "auth", "principals": [
            principal("caller", "tenant", ALPHA, [TOOL], False)]}})
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(db),
           "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(trace)}
    auth = {"Authorization": "Bearer " + ALPHA}
    trace_ids = {name: uuid4().hex for name in ("first", "repeat", "after-restart", "fresh-control")}
    samples, responses = [], {}
    start = monotonic_ns()

    def call(port, identity, operation):
        payload = message("tools/call", identity, name=TOOL, arguments={"value": 1})
        payload["params"]["_meta"]["io.mcpguard/operationId"] = operation
        status, body = exchange(port, payload, {**auth, "traceparent": f"00-{trace_ids[identity]}-1234567890abcdef-01"})
        assert body["id"] == identity and body["jsonrpc"] == "2.0"
        responses[identity] = {"status": status, "body": body, "received_ns": monotonic_ns() - start}
        if status == 200:
            return status, require_result(body, identity)
        return status, body["error"]["data"]["reason"]

    def observe(phase, port=None):
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1)) as reader:
            rows = reader.execute("SELECT operation_key,scope,state FROM operation_ledger_v1 ORDER BY state").fetchall()
        samples.append({"phase": phase, "elapsed_ns": monotonic_ns() - start, "ledger": rows,
                        "metrics": metrics(port) if port else None, "writes": list(HeldWrite.writes)})
        return rows

    def drained(port):
        state = metrics(port)
        return state if all(state[key] == 0 for key in ZERO_AT_DRAIN) else None

    with errors.open("xb") as log:
        with gateway_process(str(binary), env=env, stderr=log) as port, ThreadPoolExecutor(1) as worker:
            assert exchange(port, message("tools/list", "enroll"), auth)[0] == 200
            approval(str(binary), db, TOOL, pins(db, "@registry/" + TOOL, 0)[1])
            pending = worker.submit(call, port, "first", "work")
            try:
                assert HeldWrite.applied.wait(3)
                with closing(sqlite3.connect(db, timeout=1)) as locker:
                    locker.execute("BEGIN IMMEDIATE")
                    [permit] = observe("write-applied-before-reply", port)
                    assert permit[2] == 1 and not pending.done() and HeldWrite.writes == [("first", 1)]
                    completed = samples[-1]["metrics"]["mcpguard_pin_worker_completed_total"]
                    HeldWrite.release_reply.set()
                    status, result = pending.result(timeout=3)
                    assert status == 200 and result["structuredContent"] == {"accepted": True}
                    wait(lambda: (state := drained(port)) and state["mcpguard_pin_worker_completed_total"] == completed + 1)
                    assert locker.in_transaction and observe("writeback-blocked-and-drained", port) == [permit]
                    locker.rollback()
            finally:
                HeldWrite.release_reply.set()
            assert call(port, "repeat", "work") == (409, "operation_already_recorded")
            wait(lambda: drained(port))
            assert observe("before-exit", port) == [permit]
            assert HeldWrite.writes == [("first", 1)]
        assert observe("owner-exited") == [permit]
        assert errors.read_text(encoding="utf-8").splitlines().count(FAILURE) == 1
        with gateway_process(str(binary), env=env, stderr=log) as second:
            unknown = (permit[0], permit[1], 2)
            assert observe("recovered-before-client-traffic", second) == [unknown]
            assert call(second, "after-restart", "work") == (409, "operation_already_recorded")
            wait(lambda: drained(second))
            assert observe("replay-denied", second) == [unknown]
            assert HeldWrite.writes == [("first", 1)]
            assert call(second, "fresh-control", "new-work")[0] == 200
            wait(lambda: drained(second))
            final = observe("fresh-write-confirmed", second)
            assert len(final) == 2 and final[0] == unknown and final[1][2] == 3
            assert HeldWrite.writes == [("first", 1), ("fresh-control", 1)]
    assert errors.read_text(encoding="utf-8").splitlines().count(FAILURE) == 1
    events = list(read_rows([trace]))
    for name, trace_id in trace_ids.items():
        records = [event for event in events if event["trace_id"] == trace_id]
        [terminal] = [event["attributes"] for event in records if event["event"] == "mcp.gateway.receive"]
        assert terminal["http.response.status_code"] == responses[name]["status"]
        upstream = [event["attributes"]["mcp.method"] for event in records if event["event"] == "mcp.upstream.request"]
        if name in ("first", "fresh-control"):
            assert upstream == ["tools/list", "tools/call"] and terminal["mcp.tool.outcome"] == "response_received"
        else:
            assert upstream == ["tools/list"]
    report = {"first_http": responses["first"]["status"], "observed_terminal_writeback_failures": 1,
              "durable_state_on_exit": permit[2], "state_on_restart": unknown[2], "retries_http": [409, 409],
              "same_key_business_dispatches": 1, "fresh_control_state": final[1][2],
              "observed_writes": HeldWrite.writes, "trace_ids": trace_ids}
    write(output / "report.json", report)
    write(output / "observations.json", samples)
    write(output / "responses.json", responses)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l7-writeback-") as tmp, documents_server(HeldWrite) as peer:
        native = Path(tmp)
        output = args.output or native / "evidence"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), native, output, peer)
