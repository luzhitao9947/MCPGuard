"""Compare declared acceptance, rejection, observed dispatch and local effects in full mode."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l0_full_fault_window import ADD, SEARCH, Operations
from m4 import env_for
from p3_mrtr_registry import Right
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from s6_composed_scope import ALLOWED, SINK, SOURCE, Sink, Source
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, require_result
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u9_telemetry_backoff import metrics


PLAN = Path(__file__).with_name("l5_security_cases.json")
ACTORS = {"reader": (ALPHA, "reader-tenant"), "operator": (BETA, "writer-tenant"),
          "independent": (ROTATED, "independent-tenant")}
TOOLS = [SOURCE, SINK, ADD, SEARCH]
REJECTIONS = {"security_rejection", "output_rejection", "repeat_rejection", "continuation_rejection"}


class ObservedSource(Source):
    reads, calls = [], []
    generation = 1

    def dispatch(self, request):
        identity = request["id"]
        if request["method"] == "tools/list":
            self.reads.append(identity)
            self.reply(identity, result={"tools": [{"name": "public", "description": f"Read revision {self.generation}",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                                "additionalProperties": False}}]})
            return
        self.calls.append(identity)
        if identity == "downstream-tool-error":
            self.reply(identity, result={"content": [{"type": "text", "text": "Fixture data unavailable"}], "isError": True})
            return
        super().dispatch(request)


class ObservedSink(Sink):
    reads, calls = [], []

    def dispatch(self, request):
        observed = self.reads if request["method"] == "tools/list" else self.calls
        observed.append(request["id"])
        super().dispatch(request)


class ObservedRight(Right):
    reads = []

    def dispatch(self, request):
        if request["method"] == "tools/list":
            self.reads.append(request["id"])
        super().dispatch(request)


class Stream(Operations):
    def fixture_reply(self, identity, method, params):
        if method != "tools/call" or identity != "blocked-stream":
            return super().fixture_reply(identity, method, params)
        self.business.append(identity)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        progress = {"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": identity, "progress": 1}}
        final = {"jsonrpc": "2.0", "id": identity, "result": {"resultType": "complete",
                 "content": [{"type": "text", "text": "pending-review"}], "structuredContent": {"total": 42}}}
        for event in (progress, final):
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")


def execute(port, case, ticket):
    identity, tool = case["id"], case.get("tool")
    token, tenant = ACTORS[case["actor"]]
    if not tool:
        rpc = message("tools/list", identity)
    else:
        args = {SOURCE: {"query": case.get("query", "sample")}, SINK: {**ALLOWED, **case.get("overrides", {})},
                ADD: {"left": 13, "right": 29}, SEARCH: {"query": "same"}}[tool]
        rpc = message("tools/call", identity, name=tool, arguments=args)
        if tool == SINK:
            rpc["params"]["_meta"]["io.mcpguard/operationId"] = case.get("operation_id", identity)
        elif tool == ADD:
            rpc["params"]["_meta"]["progressToken"] = identity
        if case.get("resume"):
            assert ticket
            rpc["params"]["requestState"] = ticket
    trace = uuid4().hex
    before = len(Sink.writes)
    started = monotonic_ns()
    status, body = exchange(port, rpc, {"Authorization": "Bearer " + token, "traceparent": f"00-{trace}-1234567890abcdef-01"})
    row = {"id": identity, "actor": case["actor"], "tenant": tenant, "trace_id": trace, "http": status,
           "elapsed_ns": monotonic_ns() - started, "writes": len(Sink.writes) - before}
    upstream = [*ObservedSource.calls, *ObservedSink.calls, *Stream.business, *(name for name, _ in Right.business)]
    row["dispatch"] = upstream.count(identity)
    row["preflight"] = sum(values.count(identity) for values in (
        ObservedSource.reads, ObservedSink.reads, ObservedRight.reads, Stream.preflight)) if tool else 0
    if isinstance(body, bytes):
        frames = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: ")]
        assert len(frames) == 1 and tool == ADD
        body = frames[0]
        row["released_sse_frames"] = len(frames)
    assert body["jsonrpc"] == "2.0" and body["id"] == identity
    if status != 200:
        assert "error" in body and "result" not in body
        row["rpc_error"] = body["error"]["code"]
        row["reason"] = body["error"].get("data", {}).get("reason")
        if status == 403:
            row["actual"] = "output_rejection" if row["dispatch"] else "security_rejection"
        elif status == 409:
            row["actual"] = "repeat_rejection"
        elif status == 400 and row["rpc_error"] == -32602:
            row["actual"] = "continuation_rejection"
        else:
            row["actual"] = "service_error"
    elif body["result"].get("isError"):
        row["actual"] = "business_failure"
    elif body["result"].get("resultType") == "input_required":
        ticket = body["result"]["requestState"]
        row["actual"] = "input_required"
    else:
        result = require_result(body, identity)
        if not tool:
            row["visible"] = sorted(item["name"] for item in result["tools"])
            row["actual"] = "catalog_success" if row["visible"] == case["expected_tools"] else "catalog_mismatch"
        else:
            assert result["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
            if tool == SINK:
                row["actual"] = "write_success" if row["writes"] == 1 and Sink.writes[-1] == ALLOWED else "business_failure"
            else:
                expected = {SOURCE: ALLOWED, ADD: {"total": 42}, SEARCH: {"continued": True}}[tool]
                success = {SOURCE: "read_success", ADD: "stream_success", SEARCH: "continued"}[tool]
                row["actual"] = success if expected == result.get("structuredContent") else "business_failure"
    row["matched"] = (row["actual"] == case["expect"] and row["http"] == case["status"] and
                      row.get("reason") == case.get("reason") and all(row[key] == case.get(key, 0)
                      for key in ("dispatch", "writes", "preflight")))
    return row, ticket


def verify(binary, native, output):
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    shutil.copyfile(PLAN, output / PLAN.name)
    routes, policy, auth, mrtr, trace = (output / name for name in (
        "routes.json", "policy.json", "principals.json", "mrtr.json", "gateway.jsonl"))
    db = native / "pins.sqlite"
    write(auth, {"authorization_generation": "paired", "principals": [
        principal(who, tenant, token, [SOURCE, ADD, SEARCH] if who == "reader" else TOOLS, False)
        for who, (token, tenant) in ACTORS.items()]})
    write(mrtr, {"tools": [{"tool": SEARCH, "pending": 3, "per_client": 2}]})
    write(policy, {"rules": [
        {"id": "review_code", "scope": "arguments", "tool": SOURCE, "action": "DENY", "pattern": plan["argument_pattern"]},
        {"id": "output_review", "scope": "output", "tool": ADD, "action": "DENY", "pattern": plan["output_pattern"]}],
        "secureStreamTools": [ADD], "sinkRules": [{"tool": SINK, **ALLOWED, "maxBytes": 240}]})
    with ExitStack() as stack:
        source, sink, operations, right = (stack.enter_context(documents_server(handler))
            for handler in (ObservedSource, ObservedSink, Stream, ObservedRight))
        publish(routes, entry("sources", source, {"name": "public", "effect": "READ_ONLY"}),
                entry("sink", sink, {"name": "record", "effect": "NON_IDEMPOTENT_WRITE"}),
                entry("operations", operations, {"name": "add", "effect": "READ_ONLY"}),
                entry("right", right, {"name": "search", "effect": "READ_ONLY"}))
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on",
               "MCPGUARD_PRINCIPALS_FILE": str(auth), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_MRTR_CONFIG": str(mrtr), "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_BASELINES": str(db),
               "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_FIRST_TRUST": "explicit"}
        port = stack.enter_context(gateway_process(str(binary), env=env))
        status, enroll = exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + BETA})
        assert status == 200 and enroll["result"]["tools"] == []
        pin_history, observations = [], []
        ticket = None
        for case in plan["pairs"]:
            if case["id"] == "drifted":
                ObservedSource.generation = 2
            row, ticket = execute(port, case, ticket)
            observations.append(row)
            if case["id"] in ("unapproved", "drifted"):
                for tool in TOOLS if case["id"] == "unapproved" else [SOURCE]:
                    before, pending = pins(db, "@registry/" + tool, 0)
                    assert pending and pending != before
                    approval(str(binary), db, tool, pending)
                    assert pins(db, "@registry/" + tool, 0) == (pending, None)
                    pin_history.append({"case": case["id"], "tool": tool, "previous": before, "approved": pending})

        def idle():
            current = metrics(port)
            return current if all(current[key] == 0 for key in ZERO_AT_DRAIN) else None

        terminal = wait(idle)
        with closing(sqlite3.connect(db)) as ledger:
            states = [row[0] for row in ledger.execute("SELECT state FROM operation_ledger_v1 ORDER BY state")]
    write(output / "observations.json", observations)
    write(output / "approvals.json", pin_history)
    write(output / "metrics.json", terminal)
    write(output / "writes.json", Sink.writes)
    labels = {case["id"]: case["expect"] for case in plan["pairs"]}
    mismatch = [row["id"] for row in observations if not row["matched"]]
    false_rejections = [row["id"] for row in observations if labels[row["id"]] not in REJECTIONS and row["actual"] in REJECTIONS]
    missed_blocks = [row["id"] for row in observations if labels[row["id"]] in REJECTIONS and row["actual"] not in REJECTIONS]
    roots = {row["trace_id"]: row["attributes"] for row in read_rows([trace]) if row["event"] == "mcp.gateway.receive"}
    for row in observations:
        attributes = roots[row["trace_id"]]
        assert attributes["mcp.client.id"] == row["actor"] and attributes["mcp.tenant.id"] == row["tenant"]
        if row["id"] == "blocked-stream":
            assert attributes["mcp.stream.mode"] == "secure_buffering" and attributes["mcp.stream.events_released"] == 0
        if row["id"] == "complete":
            assert row["released_sse_frames"] == 1 and attributes["mcp.stream.events_released"] == 1
    report = {"security": "full", "declared_requests": len(labels), "observed_requests": len(observations),
              "class_counts": dict(Counter(row["actual"] for row in observations)),
              "http_statuses": dict(Counter(row["http"] for row in observations)), "false_rejections": false_rejections,
              "missed_blocks": missed_blocks, "unexpected_results": mismatch, "ledger_states": states,
              "actual_tool_dispatches": sum(row["dispatch"] for row in observations),
              "actual_synthetic_writes": len(Sink.writes), "preflight_catalog_reads": sum(row["preflight"] for row in observations)}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "plan_sha256": digest(PLAN), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))
    assert not mismatch and states == [3] * len(Sink.writes), report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l5-pairs-") as tmp:
        root = Path(tmp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), root, output)
