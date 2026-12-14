"""Compare five live retention settings and one audit-assisted diagnosis."""
import argparse
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
from statistics import quantiles
import tempfile
from time import monotonic, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, wait
from m4 import env_for
from s2_principals import write
from s8_diagnostic_spool import MeteredReceiver
from tools.o7_spool import candidates, collector_rows
from tools.trace_report import read_rows
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


CASES = (("live", "healthy", 200), ("live", "upstream_http", 503), ("closed", "connect_failure", 502)) * 8


def evaluate(rows, original, truth):
    guesses = candidates(rows)
    exact = true_positive = false_positive = unclassified = 0
    by_trace = Counter(trace for trace, _ in {(row["trace_id"], row["span_id"]) for row in rows})
    for guess in guesses:
        expected = truth[guess["trace_id"]]
        boundaries = {row["boundary"] for row in guess["candidates"] if row["evidence"] == "observed"}
        exact += guess["status"] == "HEALTHY" if expected == "healthy" else boundaries == {expected}
        actual = set() if expected == "healthy" else {expected}
        true_positive += len(actual & boundaries)
        false_positive += len(boundaries - actual)
        unclassified += guess["status"] == "ABSTAIN"
    false_negative = sum(label != "healthy" for label in truth.values()) - true_positive
    precision = true_positive / (true_positive + false_positive) if true_positive + false_positive else None
    recall = true_positive / (true_positive + false_negative)
    f1 = 2 * true_positive / (2 * true_positive + false_positive + false_negative)
    return {"exact": exact, "requests": len(truth), "complete_traces": sum(by_trace[key] == original[key] for key in truth),
            "reported_boundaries": sum(len(row["candidates"]) for row in guesses), "precision": precision, "recall": recall,
            "f1": f1, "unclassified_requests": unclassified + len(truth) - len(guesses), "diagnoses": guesses}


def run(binary, output, native, mode):
    output.mkdir()
    audit, routes = output / "audit.jsonl", output / "routes.json"
    truth = {}
    latencies = []
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server(Peer))
        closed = stack.enter_context(socket.socket())
        closed.bind(("127.0.0.1", 0))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches, collector.wire_bytes = False, [], []
        start_collector(collector, stack)
        publish(routes, entry("live", upstream), entry("closed", closed.getsockname()[1]))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(audit),
               "MCPGUARD_OTLP_PORT": str(collector.server_port)}
        if mode in {"structure", "diagnostic"}:
            env.update(MCPGUARD_OTLP_SPOOL_PROFILE=mode, MCPGUARD_OTLP_SPOOL=str(native / (mode + ".sqlite")),
                       MCPGUARD_OTLP_SPOOL_ROWS="16", MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB="64", MCPGUARD_OTLP_SPOOL_DATABASE_KIB="256")
        else:
            env["MCPGUARD_OTLP_RETENTION"] = mode
        auth = {"Authorization": "Bearer " + TOKEN}
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            for attempt, retry_wait in enumerate((.13, .23, .43, .83, 0), 1):
                assert exchange(port, message("ping", f"prime-{attempt}"), auth)[0] == 200
                wait(lambda: metrics(port)["mcpguard_telemetry_export_failure_total"] == attempt)
                sleep(retry_wait)
            before = resource_sample(pid)
            start = monotonic()
            for index, (route, expected, status) in enumerate(CASES):
                trace = uuid4().hex
                query = "fixture-busy" if status == 503 else "fixture"
                request = message("tools/call", index, name=route + "__search", arguments={"query": query})
                sent = monotonic()
                actual, _ = exchange(port, request, {**auth, "traceparent": f"00-{trace}-1234567890abcdef-01"})
                latencies.append((monotonic() - sent) * 1000)
                assert actual == status
                truth[trace] = expected
            load_seconds = monotonic() - start
            assert load_seconds < 1.25, load_seconds
            sleep(.05)
            collector.available = True
            end_metrics = wait(lambda: (m if (m := metrics(port))["mcpguard_telemetry_export_spans_delivered_total"] and
                not any(m[key] for key in ("mcpguard_telemetry_spool_pending", "mcpguard_telemetry_critical_pending",
                                           "mcpguard_telemetry_queue_depth")) else None), seconds=11)
            after = resource_sample(pid)

    local = [row for row in read_rows([audit]) if row["trace_id"] in truth]
    observed = [row for row in collector_rows(collector.batches) if row["trace_id"] in truth]
    counts = Counter(row["trace_id"] for row in local)
    assert len(counts) == len(CASES) and set(counts.values()) == {4}
    assert 0 < len(observed) <= 64
    report = {"confirmed_case_spans": len(observed), "wire_bytes_including_priming": sum(collector.wire_bytes),
              "gateway_cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"], "gateway_peak_rss_kib": after["peak_rss_kib"],
              "load_seconds": load_seconds, "request_p95_ms": quantiles(latencies, n=100, method="inclusive")[94],
              **evaluate(observed, counts, truth)}
    write(output / "report.json", report)
    write(output / "collector.json", collector.batches)
    write(output / "truth.json", truth)
    write(output / "metrics.json", end_metrics)
    if mode == "diagnostic":
        fused = {**evaluate([*observed, *local], counts, truth), "collected_case_spans": len(observed), "used_case_spans": len(local),
                 "additional_local_audit_bytes": audit.stat().st_size}
        write(output / "audit-assisted.json", fused)
    else:
        fused = None
    return report, fused


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="s8-native-retention-") as directory:
        result = {}
        for mode in ("unfiltered", "critical", "fault-trace", "structure", "diagnostic"):
            report, fused = run(binary, args.output / mode, Path(directory), mode)
            result[mode] = {key: value for key, value in report.items() if key != "diagnoses"}
            if fused:
                result["audit_assisted"] = {key: value for key, value in fused.items() if key != "diagnoses"}
    write(args.output / "report.json", result)
    write(args.output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {str(item.relative_to(args.output)): digest(item)
        for item in args.output.rglob("*") if item.is_file()}})
    print(json.dumps(result))
