"""Run and verify the predeclared equal-work capacity comparison on frozen local fixtures."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import median, quantiles
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests/integration/l1_capacity.py"


def windows():
    yield "curve", ["--rates", "12", "24", "32", "36", "48", "72", "96", "144", "192", "288",
                    "--seconds", "3", "--clients", "32"]
    for group, repeat, rate, extra in (
        ("primary", 6, 72, []), ("two-slots", 2, 72, ["--slow-slots", "2"]),
        ("scoped", 2, 48, ["--full", "--subscriptions", "--mix", "fast", "catalog", "slow", "cancel", "stream",
                          "--consumer-ms", "18", "--producer-ms", "12"])):
        for i in range(repeat):
            order = ["disjoint", "branch"] if i % 2 == 0 else ["branch", "disjoint"]
            yield f"{group}-{i}", ["--seed", str(812730 + i), "--rates", str(rate), "--seconds", "8",
                                  "--clients", "32", "--policies", *order, *extra]


def read_checked(directory, manifest, name):
    data = (directory / name).read_bytes()
    if sha256(data).hexdigest() != manifest["sha256"][name]:
        raise ValueError(f"Changed artifact: {directory.name}/{name}")
    return json.loads(data)


def validate_window(directory, binary_hash):
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["gateway_sha256"] != binary_hash or manifest["runner_sha256"] != sha256(RUNNER.read_bytes()).hexdigest():
        raise ValueError("Unrecognized gateway or load generator")
    plan = read_checked(directory, manifest, "plan.json")
    if sha256((directory / "plan.json").read_bytes()).hexdigest() != manifest["plan_sha256"]:
        raise ValueError("Different request plan")
    observed = {}
    for mode in ("disjoint", "branch"):
        samples = read_checked(directory, manifest, f"{mode}/requests.json")
        summary = read_checked(directory, manifest, f"{mode}/summary.json")
        metrics = read_checked(directory, manifest, f"{mode}/metrics.json")
        if any(metrics[key] for key in ("mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
                                        "mcpguard_proxy_request_contexts", "mcpguard_upstream_requests")):
            raise ValueError("Retained resources at the end of a window")
        for request, row in zip(plan, samples, strict=True):
            if any(request[field] != row[field] for field in ("id", "kind", "actor", "step")):
                raise ValueError("Workload schedule mismatch")
            if row["client"] == "invalid_response":
                raise ValueError("Invalid response during a capacity comparison")
        for name, summary_row in [("all", summary["all"]), *summary["classes"].items()]:
            subset = [item for item in samples if name == "all" or item["kind"] == name]
            correct = sum(item.get("semantic_success", False) for item in subset)
            if len(subset) != summary_row["offered"] or correct != summary_row["semantic_success"]:
                raise ValueError("Per-class outcome mismatch")
        observed[mode] = summary
    return observed


def compare(pair):
    reference, candidate = pair["disjoint"], pair["branch"]
    gaps = {}
    for kind in ("slow", "fast", "catalog"):
        a, b = reference["classes"][kind], candidate["classes"][kind]
        if not a["offered"] or a["offered"] != b["offered"]:
            raise ValueError("Missing or unmatched request class")
        gaps[kind + "_fraction_delta"] = (b["semantic_success"] - a["semantic_success"]) / a["offered"]
        gaps[kind + "_goodput_delta"] = b["goodput_per_s"] - a["goodput_per_s"]
    gaps["total_goodput_delta"] = candidate["all"]["goodput_per_s"] - reference["all"]["goodput_per_s"]
    gaps["client_limited"] = any(sum(row["all"]["client"].get(reason, 0) for reason in
        ("schedule_miss", "capacity_miss")) > .02 * row["planned"] for row in pair.values())
    return gaps


def conclusion(differences):
    if len(differences) != 6:
        raise ValueError("Expected six independent pairs")
    fields = ("fast_goodput_delta", "catalog_fraction_delta", "slow_fraction_delta", "total_goodput_delta")
    changes = {key: median(row[key] for row in differences) for key in fields}
    values = [row["fast_goodput_delta"] for row in differences]
    rng = Random(901721)
    bootstrap = sorted(median(rng.choices(values, k=len(values))) for _ in range(2000))
    cuts = quantiles(bootstrap, n=40, method="inclusive")
    meets = (changes["fast_goodput_delta"] >= 1 and changes["catalog_fraction_delta"] >= -.05
             and changes["slow_fraction_delta"] >= -.05 and changes["total_goodput_delta"] >= -1)
    limited = any(row["client_limited"] for row in differences)
    return {"median_deltas": changes, "fast_paired_interval_95": [cuts[0], cuts[-1]],
            "client_limited": limited, "criterion_met": None if limited else meets}


def run(binary, output):
    output.mkdir()
    binary_hash = sha256(binary.read_bytes()).hexdigest()
    schedule = list(windows())
    (output / "design.json").write_text(json.dumps({"binary_sha256": binary_hash, "windows": schedule,
        "runner_sha256": sha256(RUNNER.read_bytes()).hexdigest(), "analysis_sha256": sha256(Path(__file__).read_bytes()).hexdigest()},
        indent=2) + "\n")
    differences = {}
    for name, args in schedule:
        print(f"begin {name}", flush=True)
        directory = output / name
        with (output / f"{name}.log").open("x") as log:
            subprocess.run([sys.executable, "-B", str(RUNNER), str(binary), "--output", str(directory), *args],
                           check=True, stdout=log, stderr=subprocess.STDOUT, timeout=180)
        observed = validate_window(directory, binary_hash)
        if name != "curve":
            differences[name] = compare(observed)
        print(f"verified {name}", flush=True)
    primary = [row for name, row in differences.items() if name.startswith("primary-")]
    (output / "pairs.json").write_text(json.dumps(differences, indent=2) + "\n")
    (output / "primary.json").write_text(json.dumps(conclusion(primary), indent=2) + "\n")
    (output / "manifest.json").write_text(json.dumps({
        path.relative_to(output).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in sorted(output.rglob("*")) if path.is_file()}, indent=2) + "\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    run(args.gateway.resolve(strict=True), args.output.resolve())
