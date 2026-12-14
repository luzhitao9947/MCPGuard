"""Compare A–G on two new local validation windows with exact body and span accounting."""
import argparse
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import socket
from statistics import quantiles
import tempfile
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l4_boundary import Peer
from m4 import env_for
from s2_principals import write
from s8_diagnostic_spool import MeteredReceiver
from s8_retention_matrix import evaluate
from tools.o7_spool import FIELDS, candidates, collector_rows
from tools.trace_report import read_rows
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


ARMS = {"A": "unfiltered", "B": "critical", "C": "fault-trace", "D": "structure",
        "E": "diagnostic", "F": "diagnostic", "G": "boundary"}
EXPECTED = {"healthy": 200, "upstream_http": 503, "response_missing": 502, "tool_error": 200,
            "connect_failure": 502, "authentication_denied": 401}
SEEDS = (764391, 882419)
BODY_BUDGET, SPAN_BUDGET, SERIALIZED_BUDGET = 24576, 48, 16384


def projected(batches, sizes, identities, profile):
    spent, spans = 0, []
    for batch, body_bytes in zip(batches, sizes, strict=True):
        if profile == "body" and spent + body_bytes > BODY_BUDGET:
            break
        if profile in {"all", "body"}:
            spent += body_bytes
        if not batch["accepted"]:
            continue
        for span in batch["spans"]:
            if span["traceId"] not in identities:
                continue
            if profile == "serialized":
                size = len(json.dumps(span, ensure_ascii=False, separators=(",", ":")).encode())
                if spent + size > SERIALIZED_BUDGET:
                    return spent, spans
                spent += size
            if profile == "spans" and len(spans) == SPAN_BUDGET:
                return spent, spans
            spans.append(span)
    return spent, spans


def assess(output, profile, spans, charged, audit, truth, original):
    start = monotonic_ns()
    rows = list(collector_rows([{"accepted": True, "spans": spans}]))
    if audit:
        rows.extend(row for row in read_rows([audit]) if row["trace_id"] in truth)
    for row in rows:
        row["attributes"] = {k: v for k, v in row["attributes"].items() if k in FIELDS}
    guesses = candidates(rows)
    duration = monotonic_ns() - start
    write(output / (profile + "-predictions.json"), guesses)
    scored = evaluate(rows, original, truth)
    assert scored.pop("diagnoses") == guesses
    coverage = len(truth) - scored["unclassified_requests"]
    true_classes = Counter()
    alarms = 0
    for guess in guesses:
        expected = truth[guess["trace_id"]]
        observed = {(item["server"], item["boundary"]) for item in guess["candidates"] if item["evidence"] == "observed"}
        if expected == "healthy":
            correct = guess["status"] == "HEALTHY"
            alarms += bool(observed)
        else:
            server = {"authentication_denied": "gateway", "connect_failure": "closed"}.get(expected, "documents")
            correct = observed == {(server, expected)}
        true_classes[expected] += int(correct)
    assert sum(true_classes.values()) == scored["exact"] and len({row["trace_id"] for row in guesses}) == len(guesses)
    return {**scored, "exact_by_class": true_classes, "remote_spans": len(spans), "diagnosis_ns": duration,
            "healthy_false_alarms": alarms, "coverage": coverage / len(truth), "abstention_rate": 1 - coverage / len(truth),
            "selective_accuracy": scored["exact"] / coverage if coverage else None,
            "otlp_body_bytes": charged if profile in {"all", "body"} else None,
            "serialized_span_bytes": charged if profile == "serialized" else None,
            "otlp_bytes_per_correct": charged / scored["exact"] if profile in {"all", "body"} and scored["exact"] else None,
            "local_audit_bytes": audit.stat().st_size if audit else 0}


def run(binary, output, native, arm, routes, truth):
    output.mkdir()
    audit = native / f"{arm}.jsonl" if arm == "F" else None
    calls = []
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches, receiver.wire_bytes = False, [], []
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_OTLP_PORT": str(receiver.server_port)}
        if arm in "ABC":
            env["MCPGUARD_OTLP_RETENTION"] = ARMS[arm]
        else:
            env.update(MCPGUARD_OTLP_SPOOL_PROFILE=ARMS[arm], MCPGUARD_OTLP_SPOOL=str(native / (arm + ".sqlite")),
                       MCPGUARD_OTLP_SPOOL_ROWS="16", MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB="64",
                       MCPGUARD_OTLP_SPOOL_DATABASE_KIB="256", MCPGUARD_OTLP_SPOOL_WIRE_GROUPS="1")
        if audit:
            env["MCPGUARD_TRACE_LOG"] = str(audit)
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            for attempt, pause in enumerate((.13, .23, .43, .83, 0), 1):
                assert exchange(port, message("ping", f"prime-{attempt}"), {"Authorization": "Bearer " + TOKEN})[0] == 200
                wait(lambda: metrics(port)["mcpguard_telemetry_export_failure_total"] == attempt)
                sleep(pause)
            initial = resource_sample(pid)
            for identity, label in truth.items():
                destination = "closed" if label == "connect_failure" else "documents"
                credential = "unregistered-validation-fixture" if label == "authentication_denied" else TOKEN
                headers = {"Authorization": "Bearer " + credential, "traceparent": f"00-{identity}-1234567890abcdef-01"}
                rpc = message("tools/call", identity, name=destination + "__search", arguments={"query": "local-private-query"})
                start = monotonic_ns()
                status, _ = exchange(port, rpc, headers)
                calls.append({"trace": identity, "status": status, "client_ns": monotonic_ns() - start})
                assert status == EXPECTED[label], (status, label)
            wait(lambda: metrics(port)["mcpguard_telemetry_queue_depth"] == 0)
            sleep(.05)
            assert len(receiver.batches) == 5 and not any(batch["accepted"] for batch in receiver.batches)
            receiver.available = True
            final = wait(lambda: (s if (s := metrics(port))["mcpguard_telemetry_export_spans_delivered_total"] and
                          not any(s[name] for name in ("mcpguard_telemetry_spool_pending", "mcpguard_telemetry_critical_pending",
                                                       "mcpguard_telemetry_queue_depth")) else None), seconds=9)
            last = resource_sample(pid)

    blocks = receiver.batches
    sizes = receiver.wire_bytes
    wire = [item for batch in blocks if batch["accepted"] for item in batch["spans"]]
    assert final["mcpguard_telemetry_export_spans_delivered_total"] == len(wire)
    assert len(wire) == len({(item["traceId"], item["spanId"]) for item in wire})
    assert not any(value in json.dumps(wire) for value in (TOKEN, "local-private-query", "unregistered-validation-fixture"))
    original = {identity: 2 if label == "authentication_denied" else 4 for identity, label in truth.items()}
    if audit:
        assert Counter(row["trace_id"] for row in read_rows([audit]) if row["trace_id"] in truth) == original
        (output / "audit.jsonl").write_bytes(audit.read_bytes())
    for name, data in (("collector", blocks), ("body-sizes", sizes), ("metrics", final), ("client", calls)):
        write(output / f"{name}.json", data)
    report = {"arm": arm, "profile": ARMS[arm], "actual_wire_body_bytes": sum(sizes), "confirmed_spans": len(wire),
              "rejected_priming_bytes": sum(sizes[:5]), "received_duplicate_spans": 0,
              "gateway_cpu_ticks": last["cpu_ticks"] - initial["cpu_ticks"], "gateway_peak_rss_kib": last["peak_rss_kib"],
              "database_peak_bytes": final["mcpguard_telemetry_spool_disk_peak_bytes"],
              "audit_bytes": audit.stat().st_size if audit else 0,
              "request_p99_ms": quantiles([item["client_ns"] / 1e6 for item in calls], n=100, method="inclusive")[98]}
    for profile in ("all", "body", "spans", "serialized"):
        charged, spans = projected(blocks, sizes, truth, profile)
        report[profile] = assess(output, profile, spans, charged, audit, truth, original)
    write(output / "report.json", report)
    return report


def verify(binary, output, native):
    results = []
    with documents_server(Peer) as peer, socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        routes = output / "routes.json"
        publish(routes, entry("documents", peer), entry("closed", closed.getsockname()[1]))
        for index, seed in enumerate(SEEDS):
            directory = output / str(seed)
            directory.mkdir()
            scratch = native / str(seed)
            scratch.mkdir()
            labels = list(EXPECTED) * 4
            Random(seed).shuffle(labels)
            order = list(ARMS) if not index else list(reversed(ARMS))
            Peer.cases = {uuid4().hex: label for label in labels}
            write(directory / "plan.json", {"seed": seed, "order": order, "trace_ids": list(Peer.cases)})
            arms = {arm: run(binary, directory / arm, scratch, arm, routes, Peer.cases) for arm in order}
            write(directory / "truth.json", Peer.cases)
            baseline, candidate = arms["E"]["body"], arms["G"]["body"]
            gain = candidate["exact"] - baseline["exact"]
            met = gain >= 1 and candidate["healthy_false_alarms"] <= baseline["healthy_false_alarms"]
            results.append({"seed": seed, "gain": gain, "criterion_met": met, "arms": arms})
    write(output / "comparison.json", {"criterion_met": all(row["criterion_met"] for row in results), "windows": results})
    print(json.dumps([{**{key: row[key] for key in ("seed", "gain", "criterion_met")},
                       "body_exact": {arm: details["body"]["exact"] for arm, details in row["arms"].items()}}
                      for row in results]))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--protocol", required=True, type=Path)
    cli.add_argument("--expected-sha256", required=True)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    if digest(binary) != args.expected_sha256:
        raise ValueError("Different executable from the declared experiment")
    args.output.mkdir()
    (args.output / "protocol.md").write_bytes(args.protocol.read_bytes())
    with tempfile.TemporaryDirectory(prefix="l4-compare-") as temp:
        verify(binary, args.output, Path(temp))
    write(args.output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "o7_sha256": digest(Path(__file__).parents[2] / "tools/o7_spool.py"),
        "matrix_sha256": digest(Path(__file__).with_name("s8_retention_matrix.py")),
        "peer_sha256": digest(Path(__file__).with_name("l4_boundary.py")),
        "sha256": {item.relative_to(args.output).as_posix(): digest(item) for item in args.output.rglob("*") if item.is_file()}})
