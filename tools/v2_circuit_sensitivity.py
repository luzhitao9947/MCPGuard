"""Measure completion and amplification under two independent local fault mixes."""
import argparse
import json
from pathlib import Path
import random
from statistics import quantiles

from tools.v2_resilience_experiment import one_group
from tools.v2_stream_experiment import digest, write_csv


SETTINGS = {"off": (0, 140), "reference": (2, 140), "threshold_4": (4, 140), "cooldown_60ms": (2, 60)}
MIXES = {"intermittent": ("healthy", "catalog_once", "healthy", "tool_once") * 2,
         "persistent": ("healthy", "catalog_down", "tool_down", "tool_slow") * 2}
SEED = 904093


def run(binary, target):
    target.mkdir()
    windows, observations, logical, arrivals = [], [], [], []
    schedules = []
    for profile, conditions in MIXES.items():
        plan = dict(zip((f"case{i}" for i in range(len(conditions))), conditions))
        for repeat in range(2):
            rng = random.Random(SEED + repeat)
            order, sequence = list(plan), list(SETTINGS)
            rng.shuffle(order)
            rng.shuffle(sequence)
            schedules.append({"profile": profile, "repeat": repeat, "conditions": plan, "calls": order, "settings": sequence})
            for label in sequence:
                threshold, cooldown = SETTINGS[label]
                tasks, calls, visits, window = one_group(binary, "R5", repeat, plan, order, circuit_settings={
                    "MCPGUARD_CIRCUIT_FAILURES": str(threshold), "MCPGUARD_CIRCUIT_OPEN_MS": str(cooldown)})
                tags = {"profile": profile, "setting": label}
                observations.extend({**tags, **row} for row in tasks)
                logical.extend({**tags, **row} for row in calls)
                arrivals.extend({**tags, **row} for row in visits)
                assert all(task["arithmetic"] for task in tasks), tasks
                windows.append({**tags, **window, "p95_task_ms": quantiles([row["elapsed_ms"] for row in tasks],
                    n=20, method="inclusive")[-1]})
    for name, rows in (("windows", windows), ("tasks", observations), ("logical", logical), ("arrivals", arrivals)):
        write_csv(target / (name + ".csv"), rows)
    summary = {}
    for profile in MIXES:
        summary[profile] = {}
        for label in SETTINGS:
            tasks = [row for row in observations if row["profile"] == profile and row["setting"] == label]
            runs = [row for row in windows if row["profile"] == profile and row["setting"] == label]
            summary[profile][label] = {"tasks": len(tasks), "complete": sum(row["complete"] for row in runs),
                "degraded": sum(row["degraded"] for row in runs), "p95_task_ms": quantiles(
                    [row["elapsed_ms"] for row in tasks], n=20, method="inclusive")[-1],
                "arrival_to_nominal_ratio": sum(row["upstream_arrivals"] for row in runs) /
                    sum(row["nominal_fanout"] for row in runs)}
    (target / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (target / "manifest.json").write_text(json.dumps({"binary_sha256": digest(binary), "seed": SEED,
        "settings": SETTINGS, "schedules": schedules, "runner_sha256": digest(Path(__file__)),
        "sha256": {path.name: digest(path) for path in sorted(target.iterdir())}}, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output)))
