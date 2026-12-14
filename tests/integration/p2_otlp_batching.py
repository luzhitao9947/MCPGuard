"""Pair healthy OTLP/HTTP windows with either immediate or bounded coalesced batches."""
import argparse
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import platform
import random
from statistics import quantiles
import time

from h2_otlp_delivery import call, collector, settings
from h2_telemetry_retention import Peer, wait
from m1 import documents_server, gateway_process
from u9_telemetry_backoff import metrics
from tools.v2_stream_experiment import digest, process_sample

SEED = 866143
COUNT = 160
PREFIX = "mcpguard_telemetry_"


def save(path, result):
    with path.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2)
        file.write("\n")


def run(binary, directory, batch_wait):
    directory.mkdir()
    audit = directory / "gateway.jsonl"
    samples = []
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server(Peer))
        receiver = collector(stack)
        env = {**settings(receiver, audit), "MCPGUARD_OTLP_BATCH_WAIT_MS": str(batch_wait)}
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=env, include_pid=True))
        before = process_sample(pid)
        start = time.monotonic_ns()
        for index in range(COUNT):
            time.sleep(max(0, (start + 4_000_000 * index - time.monotonic_ns()) / 1e9))
            failed = index % 2 == 0
            samples.append(call(port, "fixture-busy" if failed else "ordinary", 503 if failed else 200))
        wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"] == 4 * COUNT)
        after, health = process_sample(pid), metrics(port)
    arrivals = receiver.rows
    assert all(batch["status"] == 200 and 1 <= len(batch["spans"]) <= 16 for batch in arrivals)
    identities = Counter((span["traceId"], span["spanId"]) for batch in arrivals for span in batch["spans"])
    logs = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert len(logs) == COUNT * 4 and all(identities[(item["trace_id"], item["span_id"])] == 1 for item in logs)
    assert health[PREFIX + "export_failure_total"] == health[PREFIX + "queue_depth"] == 0
    save(directory / "requests.json", samples)
    save(directory / "collector.json", arrivals)
    timings = [row["elapsed_ms"] for row in samples]
    online = (arrivals[-1]["at_ns"] - start) / 1e9
    return {"wait_ms": batch_wait, "connections": len({batch["port"] for batch in arrivals}),
            "batches": len(arrivals), "confirmed_spans": len(identities), "complete_groups": COUNT,
            "critical_complete_groups": sum(row["status"] == 503 for row in samples),
            "duplicates": sum(count - 1 for count in identities.values()),
            "delivery_unknown": health[PREFIX + "failed_batch_spans_total"], "elapsed_s": online,
            "confirmed_spans_per_s": len(identities) / online,
            "p95_ms": quantiles(timings, n=20, method="inclusive")[-1],
            "cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"], "peak_rss_kib": after["peak_rss_kib"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir()
    binary = args.gateway.resolve(strict=True)
    randomizer = random.Random(SEED)
    report = []
    for index in range(3):
        for delay in randomizer.sample([0, 6], 2):
            result = {"round": index, **run(binary, root / f"{index}-{delay}ms", delay)}
            report.append(result)
            print(result, flush=True)
    save(root / "report.json", report)
    save(root / "manifest.json", {"seed": SEED, "platform": platform.platform(), "gateway_sha256": digest(binary),
        "runner_sha256": digest(Path(__file__)), "sha256": {p.relative_to(root).as_posix(): digest(p)
                                                        for p in sorted(root.rglob("*")) if p.is_file()}})
