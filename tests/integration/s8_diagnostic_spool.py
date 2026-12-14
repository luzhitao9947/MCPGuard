"""Compare bounded spool profiles using collector evidence and independent loopback outcomes."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sqlite3
import tempfile
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, Receiver, wait
from m4 import env_for
from s2_principals import write
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


class MeteredReceiver(Receiver):
    def do_POST(self):
        self.server.wire_bytes.append(int(self.headers["Content-Length"]))
        super().do_POST()


def diagnosis(spans):
    [root] = [span for span in spans if span["name"] == "mcp.gateway.receive"]
    if root["status"]["code"] == 0:
        return "success"
    for span in spans:
        entries = {entry["key"]: next(iter(entry["value"].values())) for entry in span.get("attributes", [])}
        if span["name"] == "mcp.upstream.request":
            if entries.get("mcp.transport.result") == "connect_failed":
                return "connect_failed"
            if entries.get("http.response.status_code") == "503":
                return "upstream_unavailable"
        if span["name"] == "mcp.security.inspect" and entries.get("mcp.security.reason") == "invalid_token":
            return "authentication_denied"
    return "unresolved"


def run(binary, output, profile, pressure):
    output.mkdir()
    plan = [("success", "live__search", "private-fixture-query", TOKEN, 200),
            ("upstream_unavailable", "live__search", "fixture-busy", TOKEN, 503),
            ("connect_failed", "closed__search", "private-fixture-query", TOKEN, 502),
            ("authentication_denied", "live__search", "private-fixture-query", "private-invalid-credential", 401)]
    truth = {}
    checked = []
    requests = plan * (8 if pressure else 1)
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="s8-evidence-db-")))
        closed = stack.enter_context(socket.socket())
        closed.bind(("127.0.0.1", 0))
        upstream = stack.enter_context(documents_server(Peer))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches, collector.wire_bytes = not pressure, [], []
        start_collector(collector, stack)
        routes, database = output / "routes.json", temp / "spool.sqlite"
        publish(routes, entry("live", upstream), entry("closed", closed.getsockname()[1]))
        env = {**env_for("", "off"), "MCPGUARD_INSTANCE_ID": "diagnostic-fixture",
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL": str(database),
               "MCPGUARD_OTLP_SPOOL_ROWS": "16", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256",
               "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64", "MCPGUARD_OTLP_SPOOL_PROFILE": profile}
        with gateway_process(str(binary), env=env) as gateway:
            if pressure:
                assert exchange(gateway, message("ping", "prime-backoff"), {"Authorization": "Bearer " + TOKEN})[0] == 200
                wait(lambda: metrics(gateway)["mcpguard_telemetry_export_failure_total"] >= 1)
            for label, tool, query, token, expected in requests:
                trace = uuid4().hex
                start = monotonic_ns()
                status, _ = exchange(gateway, message("tools/call", "mcpguard-s8", name=tool, arguments={"query": query}),
                                     {"Authorization": "Bearer " + token, "traceparent": f"00-{trace}-1234567890abcdef-01"})
                checked.append(monotonic_ns() - start)
                assert status == expected, (label, status)
                truth[trace] = {"cause": label, "http_status": status}
            count = len(requests) + pressure
            if pressure:
                prefix = "mcpguard_telemetry_spool_"
                wait(lambda: (data if ((data := metrics(gateway))[prefix + 'groups_total{outcome="buffered"}'] +
                                       data[prefix + 'groups_total{outcome="rejected"}']) == count else None))
                collector.available = True
            snapshot = wait(lambda: (data if (data := metrics(gateway))["mcpguard_telemetry_spool_pending"] == 0
                and data['mcpguard_telemetry_spool_groups_total{outcome="buffered"}'] +
                data['mcpguard_telemetry_spool_groups_total{outcome="rejected"}'] == count else None))
            assert bool(snapshot["mcpguard_telemetry_spool_dropped_spans_total"]) == pressure
        with sqlite3.connect(database) as db:
            rows = db.execute("SELECT state, confirmed, payload FROM batches ORDER BY id").fetchall()
        assert rows and (pressure or (len(rows) == len(plan) and all(state == 2 and confirmed > 0 for state, confirmed, _ in rows)))
        disk_bytes = database.stat().st_size
    spans = [span for batch in collector.batches for span in batch["spans"]]
    assert sum(confirmed or 0 for state, confirmed, _ in rows if state == 2) == len(spans)
    assert spans and {span["traceId"] for span in spans} <= truth.keys()
    for span in spans:
        assert len(json.dumps(span, separators=(",", ":"), ensure_ascii=False).encode()) <= 1024
    retained = json.dumps(spans)
    for private in ("private-fixture-query", TOKEN, "private-invalid-credential", "fault.injected", "fault.rule_id"):
        assert private not in retained
    assert all(("attributes" in span) == (profile == "diagnostic")
               for span in spans if span["name"] == "mcp.gateway.receive")
    observed_traces = {span["traceId"] for span in spans}
    predictions = {trace: diagnosis([span for span in spans if span["traceId"] == trace]) if trace in observed_traces
                   else "unobserved" for trace in truth}
    structure = [{key: value for key, value in span.items() if key != "attributes"} for span in spans]
    matched_structure = {trace: diagnosis([span for span in structure if span["traceId"] == trace])
                         for trace in observed_traces}
    correct = sum(predictions[trace] == observed["cause"] for trace, observed in truth.items())
    assert correct == (len(observed_traces) if profile == "diagnostic" else
                       sum(truth[trace]["cause"] == "success" for trace in observed_traces)), predictions
    assert pressure or observed_traces == truth.keys()
    write(output / "collector.json", collector.batches)
    write(output / "ground-truth.json", truth)
    write(output / "predictions.json", predictions)
    write(output / "structure-on-same-spans.json", matched_structure)
    write(output / "metrics.json", snapshot)
    return {"fully_diagnosed": correct, "cases": len(truth), "confirmed_spans": len(spans),
            "confirmed_traces": len(observed_traces), "collector_body_bytes": sum(collector.wire_bytes),
            "database_bytes": disk_bytes, "maximum_request_ns": max(checked),
            "fully_diagnosed_structure_on_same_spans": sum(cause == truth[trace]["cause"]
                for trace, cause in matched_structure.items())}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--pressure", action="store_true")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s8-spool-proof-") as temp:
        binary = args.gateway.resolve(strict=True)
        output = args.output or Path(temp) / "results"
        output.mkdir()
        result = {profile: run(binary, output / profile, profile, args.pressure) for profile in ("structure", "diagnostic")}
        write(output / "report.json", result)
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
            "runner_sha256": digest(Path(__file__)), "sha256": {str(item.relative_to(output)): digest(item)
                for item in output.rglob("*") if item.is_file()}})
        print(json.dumps(result))
