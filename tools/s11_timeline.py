"""Check the resource and outcome trajectory of a completed S11 fixed-arrival run."""
import argparse
from collections import Counter
from hashlib import file_digest
import json
from math import isfinite
from pathlib import Path


GAUGES = (
    "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
    "mcpguard_telemetry_spool_pending", "mcpguard_telemetry_spool_staging_spans",
)
RESOURCE_MAX = ("peak_rss_kib", "descriptors", "threads")
COLLECTOR_TOTALS = ("confirmed_spans", "confirmed_batches", "refused_spans", "refused_batches", "total_bytes")


def nondecreasing(previous, current):
    return all(type(value) is int and value >= previous.get(key, 0) for key, value in current.items()) and all(
        current.get(key, 0) >= value for key, value in previous.items()
    )


def checked_file(directory, manifest, name):
    path = directory / name
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != manifest["sha256"].get(name):
            raise ValueError(f"Timeline artifact digest mismatch: {name}")
    return path


def phase_for_interval(previous, current, planned):
    outage, restore = planned // 4, 3 * planned // 4
    if current <= outage:
        return "before_refusal"
    if previous >= restore:
        return "after_restore"
    if previous >= outage and current <= restore:
        return "refusal_window"
    return "crosses_transition"


def verify_timeline(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    report = json.loads(checked_file(directory, manifest, "report.json").read_text(encoding="utf-8"))
    series = checked_file(directory, manifest, "periodic.jsonl")
    rate = manifest["rate"]
    planned = manifest["duration_seconds"] * rate
    interval = max(rate, min(rate * 10, planned // 2))
    cadence = range(interval, planned + 1, interval)
    parents = {"counts": {}, "collector": {}, "elapsed_s": -1, "recorded": 0, "offered": 0}
    peaks = dict.fromkeys((*RESOURCE_MAX, *GAUGES), 0)
    phases = {phase: {"sampled_offers": 0, "outcomes_recorded": Counter()}
              for phase in ("before_refusal", "refusal_window", "after_restore", "crosses_transition")}
    first_refusal = recovery = None

    with series.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream):
            sample = json.loads(line)
            last = index == len(cadence)
            if index > len(cadence) or (sample["terminal"], sample["offered"]) != (
                ("draining", planned) if last else ("running", cadence[index])
            ):
                raise ValueError(f"Unexpected checkpoint order at line {index + 1}")
            elapsed = sample["elapsed_s"]
            if not (isfinite(elapsed) and elapsed > parents["elapsed_s"] and
                    parents["recorded"] <= sample["recorded"] == sum(sample["counts"].values()) <= sample["offered"] and
                    nondecreasing(parents["counts"], sample["counts"])):
                raise ValueError(f"Invalid clock or outcome totals at line {index + 1}")
            collector = {key: sample["collector"].get(key, 0) for key in COLLECTOR_TOTALS}
            if not nondecreasing(parents["collector"], collector):
                raise ValueError(f"Collector totals regressed at line {index + 1}")
            if first_refusal is None and collector["refused_batches"]:
                first_refusal = elapsed
            if first_refusal is not None and recovery is None and sample["offered"] > 3 * planned // 4 and (
                collector["confirmed_batches"] > parents["collector"].get("confirmed_batches", 0)
            ):
                recovery = elapsed
            metrics = sample["gateway_metrics"]
            for key in peaks:
                value = sample["resources"][key] if key in RESOURCE_MAX else metrics[key]
                if type(value) is not int or value < 0:
                    raise ValueError(f"Invalid resource value for {key}")
                peaks[key] = max(peaks[key], value)
            if not last:
                phase = phases[phase_for_interval(parents["offered"], sample["offered"], planned)]
                phase["sampled_offers"] += sample["offered"] - parents["offered"]
                phase["outcomes_recorded"].update(Counter(sample["counts"]) - Counter(parents["counts"]))
            parents = {**sample, "collector": collector}

    if not (report["terminal"] == "completed" and parents.get("terminal") == "draining" and
            {**sample, "terminal": "completed"} == report and first_refusal is not None and recovery is not None):
        raise ValueError("Timeline does not prove the refusal, recovery and completed terminal")
    return {"binary_sha256": manifest["gateway_sha256"], "checkpoints": len(cadence) + 1, "offers": planned,
            "first_refusal_observed_s": first_refusal, "post_restore_delivery_observed_s": recovery,
            "peaks": peaks, "running_checkpoint_deltas": phases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify_timeline(args.directory), indent=2))
