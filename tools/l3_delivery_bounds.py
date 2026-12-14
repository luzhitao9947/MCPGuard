"""Post hoc missing-critical bounds and cost table. Never override the registered primary verdict."""
import argparse
import csv
from hashlib import file_digest
import json
from pathlib import Path
from statistics import median

from tools.spool_accounting import PREFIX


def interval(observed, delivered, missing):
    if any(type(n) is not int for n in (observed, delivered, missing)) or not (0 <= delivered <= observed and missing >= 0):
        raise ValueError("Invalid critical or missing counts")
    if not observed:
        return None, None
    return delivered / (observed + missing), delivered / observed


def analyze(directory, output):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    if manifest["smoke"]:
        raise ValueError("No formal inference from a smoke window")
    hashes = manifest["sha256"]
    for name, digest in hashes.items():
        path = directory / name
        if not path.resolve().is_relative_to(directory.resolve()) or path.is_symlink():
            raise ValueError("Unexpected path")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Changed input: {name}")

    def read(name):
        if name not in hashes:
            raise ValueError(f"No recorded identity: {name}")
        return json.loads((directory / name).read_bytes())

    design = read("design.json")
    if len(design["schedule"]) != 12 or design["smoke"]:
        raise ValueError("Incomplete design")
    records, primary = [], []
    for index, (profile, seed, order) in enumerate(design["schedule"]):
        pair = read(f"{index}/paired.json")
        if set(order) != {"reference", "sync", "async"} or len(order) != 3:
            raise ValueError("Unmatched budget comparison")
        limits = {}
        for arm in order:
            path = f"{index}/{arm}/disjoint"
            summary = read(f"{path}/summary.json")
            before, after = read(f"{path}/initial-metrics.json"), read(f"{path}/metrics.json")
            measured = summary["delivery"]
            def delta(name):
                return after[PREFIX + name] - before[PREFIX + name]
            generated = delta("generated_spans_total")
            accepted = delta("producer_accepted_spans_total")
            missing = generated - measured["observed_spans"]
            if missing != generated - accepted or missing < 0 or measured["critical_unobservable_possible"] != bool(missing):
                raise ValueError("Audit gap is not fully explained by production admission")
            lo, hi = interval(measured["critical_observed"], measured["critical_confirmed"], missing)
            limits[arm] = (lo, hi)
            counts = pair["arms"][arm]
            if summary["planned"] != 384 or summary["all"]["goodput_per_s"] != counts["goodput"]:
                raise ValueError("Plan or business totals changed")
            records.append({"window": index, "seed": seed, "profile": profile, "arm": arm,
                "complete_groups": measured["confirmed_groups"], "planned": summary["planned"],
                "generated": generated, "admitted": accepted, "unobserved": missing,
                "buffered": delta("buffered_spans_total"), "confirmed": measured["confirmed_spans"],
                "observed_critical": measured["critical_observed"], "confirmed_critical": measured["critical_confirmed"],
                "critical_low": lo, "critical_high": hi, **{k: counts[k] for k in ("goodput", "p99_us", "omissions",
                    "wire_bytes", "unknown", "cpu_ticks", "peak_rss_kib", "reactor_lag_us", "disk_peak", "drain_ns")}})
        if profile == "slow":
            if None in (*limits["sync"], *limits["async"]):
                raise ValueError("Undefined critical measure")
            primary.append({"window": index, "low": limits["async"][0] - limits["sync"][1],
                            "high": limits["async"][1] - limits["sync"][0]})
    if len(primary) != 6:
        raise ValueError("Incorrect primary window count")
    summary = {"checked_files": len(hashes), "registered": read("primary.json"),
               "post_hoc_bounds": primary, "median_difference_bounds": [median(row[key] for row in primary)
                                                                      for key in ("low", "high")],
               "by_condition": {}}
    for profile in ("slow", "healthy", "intermittent", "outage"):
        summary["by_condition"][profile] = {}
        for arm in ("reference", "sync", "async"):
            part = [r for r in records if r["profile"] == profile and r["arm"] == arm]
            summary["by_condition"][profile][arm] = {key: median(r[key] for r in part)
                for key in ("complete_groups", "generated", "buffered", "confirmed", "unobserved", "critical_low",
                            "critical_high", "goodput", "p99_us", "cpu_ticks", "peak_rss_kib", "reactor_lag_us",
                            "disk_peak", "unknown", "wire_bytes", "drain_ns")}
    output.mkdir()
    with (output / "windows.csv").open("x", newline="", encoding="utf-8") as target:
        table = csv.DictWriter(target, fieldnames=list(records[0]))
        table.writeheader()
        table.writerows(records)
    (output / "analysis.json").write_text(json.dumps(summary, indent=2, allow_nan=False))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    option = parser.parse_args()
    report = analyze(option.directory, option.output)
    print(report["registered"], report["median_difference_bounds"])
