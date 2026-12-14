"""Pair r3 and critical retention with a local unavailable collector and an idle recovery."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from statistics import quantiles
import time
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, process_sample


class Receiver(Collector):
    def do_POST(self):
        envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/traces"
        payload = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"]
        accepted = self.server.available
        self.server.batches.append({"at": time.monotonic(), "accepted": accepted, "spans": payload if accepted else []})
        self.send_response(200 if accepted else 503)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


class Peer(DocumentsHandler):
    def dispatch(self, request):
        if request["params"].get("arguments", {}).get("query") == "fixture-busy":
            self.reply(request["id"], status=503, error={"code": -32000, "message": "Controlled service unavailable"})
        else:
            super().dispatch(request)


def wait(predicate, seconds=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for OTLP worker")


def measure(binary, root, retain):
    root.mkdir()
    audit, policy = root / "audit.jsonl", root / "policy.json"
    policy.write_text('{"rules":[{"id":"synthetic_scope","scope":"arguments","action":"DENY","pattern":"fixture-deny"}]}',
                      encoding="utf-8")
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server(Peer))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches = False, []
        start_collector(receiver, stack)
        environment = {**env_for("", "off"), "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_METRICS": "on",
            "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy), "MCPGUARD_TOKEN": TOKEN}
        if retain:
            environment["MCPGUARD_OTLP_RETENTION"] = retain
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=environment, include_pid=True))
        samples = []

        def call(query, expected, measured=False):
            identity = uuid4().hex
            started = time.monotonic_ns()
            status, reply = exchange(port, message("tools/call", identity, name="documents__search", arguments={"query": query}),
                {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{identity}-1234567890abcdef-01"})
            assert status == expected and reply["id"] == identity
            if measured:
                samples.append({"case": identity, "status": status, "elapsed_ms": (time.monotonic_ns() - started) / 1e6})

        startup, initial = time.monotonic(), process_sample(pid)
        failed = "mcpguard_telemetry_export_failure_total"
        while metrics(port)[failed] < 6:
            assert time.monotonic() - startup < 6
            call("ordinary-warmup", 200)
            time.sleep(0.035)
        for _ in range(18):
            call("fixture-deny", 403, True)
            call("fixture-busy", 503, True)
        for _ in range(12):
            call("ordinary", 200, True)
        wait(lambda: metrics(port)["mcpguard_telemetry_queue_depth"] == 0)
        outage, offline = metrics(port), process_sample(pid)
        if retain:
            pending = outage["mcpguard_telemetry_critical_pending"]
            assert 0 < pending <= 64
            if retain == "critical":
                assert pending == 64
            assert outage["mcpguard_telemetry_critical_retention_drops_total"] > 0
        restored = time.monotonic()
        receiver.available = True
        if retain:
            wait(lambda: metrics(port)["mcpguard_telemetry_export_spans_delivered_total"] >= pending)
        else:
            time.sleep(2.1)
        idle = [batch for batch in receiver.batches if batch["at"] >= restored and batch["accepted"]]
        call("ordinary-recovery", 200)
        wait(lambda: metrics(port)["mcpguard_telemetry_export_spans_delivered_total"] > 0)
        final = metrics(port)
    local = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    cases = {row["case"] for row in samples}
    identities = [(span["traceId"], span["spanId"]) for batch in receiver.batches for span in batch["spans"]]
    seen = set(identities)
    relevant = [row for row in local if row["trace_id"] in cases]
    critical, normal = ([row for row in relevant if row["failed"] is state] for state in (True, False))
    delivered = [{"trace_id": row["trace_id"], "span_id": row["span_id"]} for row in relevant
                 if (row["trace_id"], row["span_id"]) in seen]
    traces = {case: [(row["trace_id"], row["span_id"]) in seen for row in relevant if row["trace_id"] == case] for case in cases}
    assert len(traces) == 48 and all(trace for trace in traces.values())
    for name, value in (("requests.json", samples), ("accepted.json", delivered)):
        (root / name).write_text(json.dumps(value, indent=2), encoding="utf-8")
    report = {"critical_total": len(critical), "critical_delivered": sum((row["trace_id"], row["span_id"]) in seen for row in critical),
              "ordinary_total": len(normal), "ordinary_delivered": sum((row["trace_id"], row["span_id"]) in seen for row in normal),
              "complete_traces": sum(all(flags) for flags in traces.values()), "cohort_traces": len(traces),
              "duplicates": len(identities) - len(seen), "first_idle_export_after_restore_s": idle[0]["at"] - restored if idle else None,
              "outage_cpu_ticks": offline["cpu_ticks"] - initial["cpu_ticks"], "peak_rss_kib": offline["peak_rss_kib"],
              "p95_ms": quantiles([row["elapsed_ms"] for row in samples], n=20, method="inclusive")[-1],
              "p99_ms": quantiles([row["elapsed_ms"] for row in samples], n=100, method="inclusive")[-1],
              "gateway_sha256": digest(binary), "outage_metrics": outage, "final_metrics": final}
    assert report["duplicates"] == 0
    if retain == "critical":
        assert report["critical_delivered"] == 64 and idle
    elif retain == "fault-trace":
        assert report["critical_delivered"] > 0 and report["complete_traces"] > 0 and report["ordinary_delivered"] > 0 and idle
    else:
        assert not idle and report["critical_delivered"] == 0
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--baseline", type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--fault-trace", action="store_true")
    args = cli.parse_args()
    root = args.output.resolve()
    root.mkdir()
    mode = "fault-trace" if args.fault_trace else "critical"
    reports = {name: measure(path.resolve(strict=True), root / name, name if name != "r3" else None) for name, path in
               (("r3", args.baseline), (mode, args.gateway)) if path is not None}
    (root / "report.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps({"runner_sha256": digest(Path(__file__)), "sha256": {
        path.relative_to(root).as_posix(): digest(path) for path in sorted(root.rglob("*")) if path.is_file()}}, indent=2), encoding="utf-8")
    print(json.dumps({key: {k: v for k, v in value.items() if not k.endswith("_metrics")} for key, value in reports.items()}))
