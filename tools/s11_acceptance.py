"""Verify a completed saturation run from its manifest and per-offer records."""
import argparse
from collections import Counter, defaultdict
import csv
from hashlib import file_digest
from heapq import heappush, heapreplace
import json
from pathlib import Path


REQUIRED_FILES = {"checkpoint.json", "experiment.json", "report.json", "requests.csv", "spool.sqlite"}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class UpperTailP95:
    """Keep only the ranks needed for statistics.quantiles(..., method='inclusive')[94]."""

    def __init__(self, count):
        lower_rank, self.remainder = divmod(95 * (count - 1), 100)
        self.capacity = count - lower_rank if count >= 2 else 0
        self.heap = []

    def add(self, value):
        if len(self.heap) < self.capacity:
            heappush(self.heap, value)
        elif self.capacity and value > self.heap[0]:
            heapreplace(self.heap, value)

    def percentile(self):
        if not self.capacity:
            return None
        # The two smallest retained values bracket p95. The second is a child of the root.
        low = self.heap[0]
        high = min(self.heap[1:3])
        return ((100 - self.remainder) * low + self.remainder * high) / 100


def verify(directory, allow_staged=False):
    manifest = read(directory / "manifest.json")
    hashes = manifest["sha256"]
    if missing := REQUIRED_FILES - hashes.keys():
        raise ValueError(f"Manifest omits required artifacts: {', '.join(sorted(missing))}")
    for name, expected in hashes.items():
        path = directory / name
        if Path(name).name != name or not path.is_file():
            raise ValueError(f"Invalid artifact path: {name}")
        with path.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"Artifact digest mismatch: {name}")
    experiment = read(directory / "experiment.json")
    if experiment != {key: value for key, value in manifest.items() if key != "sha256"}:
        raise ValueError("Experiment configuration and manifest must agree")
    seconds, rate = manifest["duration_seconds"], manifest["rate"]
    if type(seconds) is not int or type(rate) is not int or not (8 <= seconds <= 28800 and 12 <= rate <= 240):
        raise ValueError("Invalid duration or offer rate")
    report = read(directory / "report.json")
    if report["terminal"] != "completed" or report != read(directory / "checkpoint.json"):
        raise ValueError("Completed report and checkpoint must agree")
    planned = seconds * rate
    if report["offered"] != planned or report["recorded"] != planned or report["elapsed_s"] < seconds - 1 / rate:
        raise ValueError("Report does not cover the planned offer window")
    mix = manifest["mix"]
    offered = bytearray(planned)
    counts, classes = Counter(), defaultdict(Counter)
    tails = {}
    for kind in set(mix):
        success_count = report["counts"].get(f"{kind}:200", 0)
        if type(success_count) is not int or not 0 <= success_count <= planned:
            raise ValueError(f"Invalid successful offer count for {kind}")
        tails[kind] = UpperTailP95(success_count), UpperTailP95(success_count)
    with (directory / "requests.csv").open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            sequence = int(row["index"])
            if not 0 <= sequence < planned or offered[sequence] or row["kind"] != mix[sequence % len(mix)]:
                raise ValueError(f"Unexpected offer identity or class: {sequence}")
            offered[sequence] = 1
            kind, state = row["kind"], row["client_state"]
            if state == "answered":
                status = int(row["status"])
                if not 100 <= status <= 599:
                    raise ValueError(f"Invalid HTTP status: {status}")
                outcome = str(status)
                if status == 200:
                    if kind == "stream" and row.get("stream_progress") != "4":
                        raise ValueError(f"Incomplete MCP stream evidence: {sequence}")
                    response_us = int(row["result_us"])
                    tails[kind][0].add(response_us)
                    tails[kind][1].add(int(row["schedule_lag_us"]) + response_us)
            elif state == "cancel_after_progress" and kind == "stream_cancel" and row["status"] == "200" and row["stream_progress"] == "1":
                outcome = state
            elif state in {"schedule_miss", "capacity_miss", "transport_error"}:
                outcome = state
            else:
                raise ValueError(f"Unexpected client terminal: {state}")
            counts[f"{kind}:{outcome}"] += 1
            classes[kind][outcome] += 1
    if not all(offered) or dict(counts) != report["counts"]:
        raise ValueError("Offer rows do not match the reported outcomes")
    collector = report["collector"]
    metrics = report["gateway_metrics"]
    staged = metrics["mcpguard_telemetry_spool_staging_spans"]
    pending = metrics["mcpguard_telemetry_spool_pending"] + metrics["mcpguard_telemetry_queue_depth"]
    if min(collector.get("refused_batches", 0), collector.get("confirmed_batches", 0)) <= 0 or pending or (staged and not allow_staged):
        raise ValueError("Collector failure, recovery or drain has missing evidence")
    if collector["confirmed_spans"] != metrics["mcpguard_telemetry_export_spans_delivered_total"]:
        raise ValueError("Collector and gateway disagree on confirmed spans")
    if "stream_cancel" in mix and (not classes["stream_cancel"]["cancel_after_progress"] or
                                   not metrics["mcpguard_proxy_cancelled_total"]):
        raise ValueError("No cancellation observed at both client and gateway")

    return {"binary_sha256": manifest["gateway_sha256"], "duration_seconds": seconds, "rate": rate,
            "offers": planned, "collector": collector, "staging_spans_at_checkpoint": staged,
            "staging_drained": staged == 0, "classes": {name: {"outcomes": counts,
                "offer_success_fraction": counts["200"] / sum(counts.values()),
                "response_p95_us_on_http_200": tails[name][0].percentile(),
                "offer_to_result_p95_us_on_http_200": tails[name][1].percentile()} for name, counts in classes.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--allow-staged-at-checkpoint", action="store_true",
                        help="verify the frozen workload outcomes even if staged telemetry was not observed drained")
    args = parser.parse_args()
    print(json.dumps(verify(args.directory, args.allow_staged_at_checkpoint), indent=2))
