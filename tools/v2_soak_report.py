"""Summarize the resource time series of an existing verified soak archive."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import shutil
from statistics import median

from tools.v2_archive import sha, trial_files


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def series(rows, key, convert=float):
    return [convert(row[key]) for row in rows if row.get(key)]


def bounds(values):
    return {"minimum": min(values), "median": median(values), "maximum": max(values)}


def tabulate(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    for name, expected in {**manifest["data_sha256"], **manifest["config_sha256"]}.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError(f"Invalid evidence path {name}")
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"Digest mismatch {name}")
    rows = read_csv(root / "health.csv")
    windows = read_csv(root / "windows.csv")
    last = rows[-1]
    duration = float(last["elapsed_s"])
    width = 60 if duration >= 180 else duration / 3
    sections = {"startup": [row for row in rows if float(row["elapsed_s"]) <= width],
                "interior": [row for row in rows if width < float(row["elapsed_s"]) < duration - width],
                "end": [row for row in rows if float(row["elapsed_s"]) >= duration - width]}
    resource = {key: {"samples": len(group), "rss_kib": bounds(series(group, "rss_kib", int)),
                      "file_descriptors": bounds(series(group, "descriptors", int)),
                      "threads": bounds(series(group, "threads", int))}
                for key, group in sections.items()}
    first_delivery = next((row for row in rows if int(row.get("delivered") or 0)), None)
    recovery = None
    if first_delivery:
        recovery = {"first_sample_with_delivery_s": float(first_delivery["elapsed_s"]),
                    "failed_at_first_delivery_sample": int(first_delivery["exports_failed"]),
                    "additional_failed_after_first_delivery_sample": int(last["exports_failed"]) - int(first_delivery["exports_failed"]),
                    "final_spans_delivered": int(last["delivered"])}
    return {"samples": len(rows), "duration_s": duration, "window_count": len(windows), "edge_windows_s": width,
            "maximum_sample_gap_s": max((float(right["elapsed_s"]) - float(left["elapsed_s"])
                                        for left, right in zip(rows, rows[1:])), default=0.0),
            "window_requests": sum(series(windows, "requests", int)),
            "sampled_resource_usage": resource, "window_throughput_requests_per_s": bounds(series(windows, "requests_per_s")),
            "window_p95_us": bounds(series(windows, "p95_us")), "export_recovery": recovery,
            "final_counts": {key: int(last[key]) for key in ("exports_failed", "queue_dropped", "backoff_dropped")}}


def archive_completed_run(source, destination, binary):
    checkpoint_path = source / "checkpoint.json"
    if checkpoint_path.is_symlink():
        raise ValueError("Expected an immutable local checkpoint file")
    checkpoint_digest = sha(checkpoint_path)
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    if checkpoint.get("state") != "VERIFIED":
        raise ValueError("The run has no verified terminal checkpoint")
    inventory = trial_files(source)
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((source / "summary.json").read_text(encoding="utf-8"))
    seconds = manifest.get("requested_seconds")
    if (type(seconds) is not int or seconds < 5 or checkpoint.get("requested_seconds") != seconds or
            checkpoint.get("binary_sha256") != manifest.get("binary_sha256") or
            sha(binary) != manifest.get("binary_sha256") or
            any(checkpoint.get(key) != value for key, value in summary.items())):
        raise ValueError("Checkpoint, summary and frozen binary do not describe the same run")
    inventory["checkpoint.json"] = checkpoint_digest
    destination.mkdir()
    for name, expected in inventory.items():
        shutil.copyfile(source / name, destination / name)
        if sha(destination / name) != expected:
            raise ValueError(f"Artifact changed while archiving: {name}")
    evidence = tabulate(destination)
    with (destination / "requests.csv").open(encoding="utf-8", newline="") as requests:
        raw_count = sum(1 for _ in csv.DictReader(requests))
    if raw_count != summary["requests"] or evidence["window_requests"] != raw_count or evidence["samples"] != summary["turns"]:
        raise ValueError("Raw requests, time windows and health samples disagree with summary")
    profile = destination / "resource-profile.json"
    profile.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    inventory[profile.name] = sha(profile)
    (destination / "INDEX.json").write_text(json.dumps({"source": str(source), "sha256": inventory}, indent=2) + "\n", encoding="utf-8")
    return {"archived_files": len(inventory), "requested_seconds": manifest["requested_seconds"], "requests": summary["requests"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("archive", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--archive-to", type=Path)
    cli.add_argument("--frozen-binary", type=Path)
    args = cli.parse_args()
    if args.archive_to is not None or args.frozen_binary is not None:
        if args.archive_to is None or args.frozen_binary is None or args.output is not None:
            cli.error("Archive mode requires --archive-to and --frozen-binary instead of --output")
        result = archive_completed_run(args.archive.resolve(strict=True), args.archive_to.resolve(),
                                       args.frozen_binary.resolve(strict=True))
        print(json.dumps(result, indent=2))
        raise SystemExit(0)
    report = json.dumps(tabulate(args.archive.resolve(strict=True)), indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as destination:
            destination.write(report)
    else:
        print(report, end="")
