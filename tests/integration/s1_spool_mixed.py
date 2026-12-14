"""Pair live 2.2 and 2.3 telemetry on a new, catalog-heavy collector outage."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import random
from statistics import quantiles
import tempfile
import time
from uuid import uuid4

from h2_telemetry_retention import Peer, Receiver, wait
from m1 import documents_server, gateway_process
from m4 import env_for
from s1_spool_groups import Catalog
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import VERSION, exchange, message
from tools.spool_accounting import reconcile
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash

SEED = 621074
PREFIX = "mcpguard_telemetry_spool_"


def save(file, data):
    file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def sampled_bytes(directory):
    size = 0
    for path in directory.glob("spool.sqlite*"):
        try:
            size += path.stat().st_size
        except FileNotFoundError:
            pass
    return size


def run(binary, directory, wire_groups):
    directory.mkdir()
    routes, audit = directory / "routes.json", directory / "gateway.jsonl"
    resources = []
    with ExitStack() as stack:
        native = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-s1-mixed-")))
        spool = native / "spool.sqlite"
        left = stack.enter_context(documents_server(Peer))
        pages = [stack.enter_context(documents_server(Catalog)) for _ in range(4)]
        publish(routes, entry("docs", left), *[
            {"id": f"catalog-{i}", "port": port, "protocol": VERSION, "tools": [f"page-{n}" for n in range(8)]}
            for i, port in enumerate(pages)])
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.batches, receiver.available = [], False
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_CATALOG_PAGES": "8",
               "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_OTLP_PORT": str(receiver.server_port),
               "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_OTLP_SPOOL": str(spool)}
        if wire_groups:
            env["MCPGUARD_OTLP_SPOOL_WIRE_GROUPS"] = str(wire_groups)
        gateway, pid = stack.enter_context(gateway_process(str(binary), env=env, include_pid=True))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=6))

        def call(kind):
            identity = uuid4().hex
            if kind == "catalog":
                method, args, expected, spans = "tools/list", {}, 200, 36
            else:
                args = {"name": "docs__search", "arguments": {"query": "fixture-busy" if kind == "failure" else "闸门"}}
                method, expected, spans = "tools/call", 503 if kind == "failure" else 200, 4
            started = time.monotonic()
            status, body = exchange(gateway, message(method, identity, **args),
                {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{identity}-1234567890abcdef-01"})
            assert status == expected and body["id"] == identity
            return {"trace_id": identity, "status": status, "kind": kind, "expected_spans": spans,
                    "elapsed_ms": (time.monotonic() - started) * 1000}

        call("ordinary")
        wait(lambda: metrics(gateway)["mcpguard_telemetry_export_failure_total"] > 0)
        start = time.monotonic()
        records = []
        for i in range(12):
            time.sleep(max(0, start + i * 0.09 - time.monotonic()))
            jobs = [executor.submit(call, kind) for kind in ("catalog", "failure", "ordinary")]
            records.extend(job.result() for job in jobs)
            resources.append({**resource_sample(pid), "elapsed_s": time.monotonic() - start,
                              "disk_bytes": sampled_bytes(native)})
        receiver.available = True
        wait(lambda: (m if (m := metrics(gateway))[PREFIX + "pending"] == 0 and
                      m["mcpguard_telemetry_queue_depth"] == 0 and not m.get(PREFIX + "staging_spans", 0) else None), seconds=8)
        # The marker proves live export after the outage. Its spans are outside the measured cohort.
        call("ordinary")
        time.sleep(0.15)
        snapshot = metrics(gateway)
    audited = defaultdict(list)
    for line in audit.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        audited[row["trace_id"]].append(row)
    accepted = Counter((span["traceId"], span["spanId"]) for batch in receiver.batches if batch["accepted"]
                       for span in batch["spans"])
    for record in records:
        observed = audited[record["trace_id"]]
        count = sum(bool(accepted[row["trace_id"], row["span_id"]]) for row in observed)
        record["delivered_spans"] = count
        record["complete"] = count == record["expected_spans"]
        if record["kind"] == "failure":
            record["delivered_critical"] = sum(bool(accepted[row["trace_id"], row["span_id"]])
                                             for row in observed if row["failed"])
    latency = [row["elapsed_ms"] for row in records]
    save(directory / "requests.json", records)
    save(directory / "resources.json", resources)
    save(directory / "collector.json", receiver.batches)
    save(directory / "metrics.json", snapshot)
    report = {"gateway_sha256": digest(binary), "groups": len(records), "complete": sum(r["complete"] for r in records),
              "catalog_complete": sum(r["complete"] for r in records if r["kind"] == "catalog"),
              "critical_spans": 36, "critical_delivered": sum(r.get("delivered_critical", 0) for r in records),
              "duplicates": sum(count - 1 for count in accepted.values()),
              "p95_ms": quantiles(latency, n=20, method="inclusive")[-1],
              "p99_ms": quantiles(latency, n=100, method="inclusive")[-1],
              "rss_peak_kib": max(item["peak_rss_kib"] for item in resources),
              "cpu_ticks_delta": resources[-1]["cpu_ticks"] - resources[0]["cpu_ticks"],
              "sampled_disk_peak_bytes": max(item["disk_bytes"] for item in resources),
              "reactor_lag_peak_us": snapshot["mcpguard_reactor_timer_lag_peak_us"],
              "delivery_unknown": snapshot[PREFIX + "unknown_batches_total"],
              "http_deliveries_accepted": sum(batch["accepted"] for batch in receiver.batches)}
    if wire_groups:
        report["accounting"] = reconcile(snapshot)
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--baseline", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    args.output.mkdir()
    randomizer = random.Random(SEED)
    results = []
    arms = {"v2": (args.baseline, 0), "wire_one": (args.gateway, 1), "wire_eight": (args.gateway, 8)}
    for rotation in range(2):
        for label in randomizer.sample(list(arms), len(arms)):
            binary, wire_groups = arms[label]
            record = {"rotation": rotation, "mode": label,
                      **run(binary.resolve(strict=True), args.output / f"{rotation}-{label}", wire_groups)}
            results.append(record)
            print({key: value for key, value in record.items() if key != "accounting"}, flush=True)
    save(args.output / "report.json", results)
    save(args.output / "manifest.json", {"source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
         "seed": SEED, "platform": platform.platform(),
         "sha256": {path.relative_to(args.output).as_posix(): digest(path)
                    for path in sorted(args.output.rglob("*")) if path.is_file()}})
