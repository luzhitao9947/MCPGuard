"""Independently aggregate R4 receiver time buckets and generated denominators by collector."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median


def read(path):
    return json.loads(path.read_bytes())


def summarize(path):
    design = read(path / "design.json")
    totals, resources = defaultdict(Counter), defaultdict(list)
    phases = defaultdict(Counter)
    prefix = "mcpguard_telemetry_spool_"
    for job in design["jobs"]:
        directory = path / str(job["seed"])
        paired = read(directory / "paired.json")
        for arm in job["order"]:
            row = paired["arms"][arm]
            d = directory / arm / "disjoint"
            key = job["profile"] + "/" + arm
            totals[key].update(windows=1, planned=row["planned"], complete=row["complete"])
            batches = read(d / "batches.json")
            init = read(d / "initial-metrics.json")
            metrics = [read(d / "metrics.json")]
            if job["profile"] == "offline-restart":
                metrics.append(read(d / "replay-metrics.json"))

            def measured(name):
                counter = prefix + name + "_total"
                return sum(snapshot[counter] for snapshot in metrics) - init[counter]

            generated = measured("generated_critical_spans")
            confirmed = measured("fully_confirmed_critical_spans")
            charged = sum(b["bytes"] for b in batches)
            if (generated != row["critical_generated"] or confirmed != row["critical_confirmed"]
                    or not 0 <= confirmed <= generated or not charged <= job["limit"]
                    or charged != row["traffic"]["bytes"]):
                raise ValueError("independent denominator or body total mismatch")
            totals[key].update(critical_generated=generated, critical_confirmed=confirmed, bytes=charged,
                               critical_budget=measured("budget_critical_spans"), unknown=measured("unknown_spans"),
                               budget=measured("budget_spans"), claimed_replay=measured("replayed_spans"))
            for batch in batches:
                phase = ("setup" if batch["offset_ns"] is None else "recovery" if batch["epoch"] == 2
                         else "load" if batch["offset_ns"] < job["seconds"] * 10**9 else "drain")
                phases[key, phase].update(bytes=batch["bytes"], attempts=1)
                phases[key, phase]["confirmed" if batch["accepted"] else "unknown"] += len(batch["members"])
            resources[key].append(row)
    result = {}
    for key, counts in totals.items():
        trials = resources[key]
        result[key] = {**counts, "complete_fraction": counts["complete"] / counts["planned"],
                       "pooled_critical_fraction": counts["critical_confirmed"] / counts["critical_generated"]
                       if counts["critical_generated"] else None,
                       "median": {field: median(row[field] for row in trials)
                                  for field in ("goodput", "p99_us", "drain_ns", "cpu_ticks")},
                       "max": {field: max(row[field] for row in trials)
                               for field in ("peak_rss_kib", "database_peak", "disk_peak", "lag_us")},
                       "phases": {p: data for (name, p), data in phases.items() if name == key}}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(summarize(parser.parse_args().directory), indent=2))
