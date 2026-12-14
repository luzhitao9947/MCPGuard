"""Compute per-window non-dominated sets from a completed metered L4 holdout."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path


# The first-hop view uses all acquired spans. The metered view uses the actual second-hop subset.
OBJECTIVES = {
    "all": ("first_hop_bytes", "audit_bytes", "disk_peak"),
    "network": ("first_hop_bytes", "second_hop_bytes", "audit_bytes", "disk_peak"),
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_inputs(root):
    index = root / "manifest.json"
    manifest = read(index)
    paths = {item.relative_to(root).as_posix(): item for item in root.rglob("*") if item.is_file() and item != index}
    if not paths or manifest["sha256"].keys() != paths.keys():
        raise ValueError("The manifest must cover exactly the input files")
    for name, path in paths.items():
        if path.is_symlink() or digest(path) != manifest["sha256"][name]:
            raise ValueError(f"Input checksum mismatch: {name}")
    return manifest


def dominates(left, right, view):
    costs = OBJECTIVES[view]
    if left[view] < right[view] or any(left[metric] > right[metric] for metric in costs):
        return False
    return left[view] > right[view] or any(left[metric] < right[metric] for metric in costs)


def frontier(points, view):
    better = {arm: [other for other, rival in points.items() if dominates(rival, point, view)]
              for arm, point in points.items()}
    return {"maximize": view + "_exact", "minimize": OBJECTIVES[view],
            "frontier": sorted(arm for arm, rivals in better.items() if not rivals),
            "dominated_by": {arm: sorted(rivals) for arm, rivals in better.items() if rivals}}


def exact_count(predictions, truth):
    indexed = {row["trace_id"]: row for row in predictions}
    if len(indexed) != len(predictions) or not indexed.keys() <= truth.keys():
        raise ValueError("Predictions contain repeated or unplanned traces")
    exact = 0
    for trace, guess in indexed.items():
        boundaries = {(item["server"], item["boundary"]) for item in guess["candidates"]
                      if item["evidence"] == "observed"}
        target = {tuple(pair) for pair in truth[trace]}
        exact += boundaries == target if target else guess["status"] == "HEALTHY"
    return exact


def point(directory, truth, second_hop_budget):
    report = read(directory / "report.json")
    metrics = read(directory / "metrics.json")
    ingress, egress = (read(directory / name) for name in ("ingress.json", "egress.json"))
    if not egress or not len(egress) < len(ingress) or egress != ingress[:len(egress)]:
        raise ValueError("Expected an exact second-hop batch prefix")
    if any(type(row["bytes"]) is not int or row["bytes"] <= 0 for row in ingress):
        raise ValueError("Invalid OTLP request size")
    audit = directory / "audit.jsonl"
    if (directory.name == "F") != audit.is_file() or (audit.is_file() and not audit.stat().st_size):
        raise ValueError("Only F requires an independent local audit")
    costs = {"first_hop_bytes": sum(row["bytes"] for row in ingress),
             "second_hop_bytes": sum(row["bytes"] for row in egress),
             "audit_bytes": audit.stat().st_size if audit.is_file() else 0,
             "disk_peak": metrics["mcpguard_telemetry_spool_disk_peak_bytes"]}
    if not costs["second_hop_bytes"] <= second_hop_budget < costs["second_hop_bytes"] + ingress[len(egress)]["bytes"]:
        raise ValueError("The observed second-hop prefix does not match the specified body budget")
    for name, value in costs.items():
        if type(value) is not int or value < 0 or report[name] != value:
            raise ValueError(f"Recorded and independently observed {name} differ")
    if report["database_peak"] != metrics["mcpguard_telemetry_spool_database_peak_bytes"] or report["database_peak"] > costs["disk_peak"]:
        raise ValueError("Invalid SQLite database or simultaneous disk peak")
    scores = {}
    for view, charge in (("all", "first_hop_bytes"), ("network", "second_hop_bytes")):
        score = exact_count(read(directory / f"{view}-predictions.json"), truth)
        detail = report[view]
        if detail["requests"] != len(truth) or detail["exact"] != score or detail["bytes"] != costs[charge]:
            raise ValueError(f"Input observations and {view} report differ")
        scores[view] = score
    return {**scores, **costs, "database_peak": report["database_peak"],
            "first_hop_body_bytes_per_all_exact": costs["first_hop_bytes"] / scores["all"] if scores["all"] else None,
            "second_hop_body_bytes_per_network_exact": costs["second_hop_bytes"] / scores["network"] if scores["network"] else None}


def analyze(root, second_hop_budget=24576):
    manifest = verify_inputs(root)
    comparison = read(root / "comparison.json")
    if comparison["trial"] or not comparison["windows"]:
        raise ValueError("Expected a completed holdout with paired windows")
    windows = {}
    for window in comparison["windows"]:
        seed = window["seed"]
        if type(seed) is not int or seed in windows:
            raise ValueError("Invalid or repeated window seed")
        directory = root / str(seed)
        plan = read(directory / "plan.json")
        truth = read(directory / "truth.json")["expected"]
        if plan["seed"] != seed or len(plan["ids"]) != len(truth) or set(plan["ids"]) != truth.keys():
            raise ValueError("Unpaired trace ledger")
        if (len(plan["order"]) != len(window["exact"]) or set(plan["order"]) != window["exact"].keys()
                or not all(arm in {"A", "B", "C", "D", "E", "E+", "F", "G"} for arm in plan["order"])):
            raise ValueError("Unpaired study arms")
        points = {arm: point(directory / arm, truth, second_hop_budget) for arm in sorted(plan["order"])}
        if window["exact"] != {arm: row["network"] for arm, row in points.items()}:
            raise ValueError("Reported comparison disagrees with the metered scores")
        windows[seed] = {"requests_per_arm": len(truth), "points": points,
                         "views": {view: frontier(points, view) for view in OBJECTIVES}}
    return {"input_manifest_sha256": digest(root / "manifest.json"), "input_files_verified": len(manifest["sha256"]),
            "gateway_sha256": manifest["gateway_sha256"], "o7_sha256": manifest["o7_sha256"],
            "second_hop_body_budget": second_hop_budget, "analysis_sha256": digest(Path(__file__)), "windows": windows}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--second-hop-budget", type=int, default=24576)
    args = cli.parse_args()
    result = analyze(args.input, args.second_hop_budget)
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(result, target, indent=2)
        target.write("\n")
    for seed, window in result["windows"].items():
        print(seed, {view: selection["frontier"] for view, selection in window["views"].items()})
