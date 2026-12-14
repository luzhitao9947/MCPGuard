"""Compute matched comparisons from the verified MCPGuard pilot archive."""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean, stdev

from tools.v2_archive import sha


def checked_archive(root):
    records = json.loads((root / "INDEX.json").read_text(encoding="utf-8"))["sha256"]
    for relative, expected in records.items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file() or sha(path) != expected:
            raise ValueError(f"Archive mismatch: {relative}")
    return records


def read_table(root, table):
    with (root / table).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def healthy_stream_latency(row):
    first = row["first_event_ms"]
    return float(first) if row["case"] == "normal" and first and row["result_delivered"] == "True" else None


def matched_report(root, output):
    artifacts = checked_archive(root)
    performance = read_table(root, "performance/performance_windows.csv")
    by_version = {name: {} for name in ("v1", "v2")}
    for row in performance:
        key = (row["workload"], row["schedule"], int(row["repeat"]))
        target = by_version[row["version"]]
        if key in target:
            raise ValueError(f"Duplicate performance window: {key}")
        target[key] = row
    if by_version["v1"].keys() != by_version["v2"].keys():
        raise ValueError("Versions do not have matched windows")
    pairs = []
    for workload, schedule, repeat in sorted(by_version["v1"]):
        old, new = (by_version[name][workload, schedule, repeat] for name in ("v1", "v2"))
        pairs.append({"workload": workload, "schedule": schedule, "repeat": repeat,
                      "v1_completed": int(old["completed"]), "v2_completed": int(new["completed"]),
                      "v1_goodput": float(old["goodput"]), "v2_goodput": float(new["goodput"]),
                      "delta_goodput": float(new["goodput"]) - float(old["goodput"])})

    estimates = {}
    for workload, schedule in sorted({(row["workload"], row["schedule"]) for row in pairs}):
        group = [row for row in pairs if row["workload"] == workload and row["schedule"] == schedule]
        deltas = [row["delta_goodput"] for row in group]
        if len(deltas) != 3:
            raise ValueError("Expected three independent windows per paired cell")
        center = mean(deltas)
        radius = 4.303 * stdev(deltas) / math.sqrt(len(deltas))
        estimates[f"{workload}/{schedule}"] = {
            "windows": len(group), "mean_v2_minus_v1_completed_per_second": center,
            "paired_t_ci95": [center - radius, center + radius]}
    stream = read_table(root, "stream/streaming_security.csv")
    first_events = {}
    for mode in ("pass", "event", "buffer"):
        observations = [value for row in stream if row["mode"] == mode
                        for value in [healthy_stream_latency(row)] if value is not None]
        first_events[mode] = {"observations": len(observations), "mean_first_event_ms": mean(observations)}
    results = {"archive": str(root), "input_count": len(artifacts), "performance_pairs": len(pairs),
               "performance": estimates, "stream_normal_first_event": first_events}
    output.mkdir()
    with (output / "performance_pairs.csv").open("w", encoding="utf-8", newline="") as destination:
        writer = csv.DictWriter(destination, fieldnames=list(pairs[0]))
        writer.writeheader()
        writer.writerows(pairs)
    (output / "report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    print(json.dumps(matched_report(args.archive.resolve(strict=True), args.output)))
