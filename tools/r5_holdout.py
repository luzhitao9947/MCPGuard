"""Execute the six frozen R5 windows, then reconcile and score without sampling feedback."""
import argparse
from collections import Counter, defaultdict
import json
from math import comb
from pathlib import Path
from random import Random
from statistics import median
import subprocess
import sys
import tempfile

from tools.r5_development import digest, score
from tools.r5_relay import PROTOCOL, ROOT, observations, relay
from tools.r6_validation import EVIDENCE, SYSTEM, frontier, reconcile


DESIGN = ROOT / "results/r5-holdout-design-20261214/protocol.json"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def design():
    if digest(DESIGN) != "67936921405da7720462132b924d0fc323d1bddf31aeeaf0053b7f107b6f3ed5":
        raise ValueError("holdout protocol changed")
    plan, base = read(DESIGN), read(PROTOCOL)
    assert plan["inherits_sha256"] == digest(PROTOCOL)
    for window in plan["windows"]:
        assert sum(window["counts"]) == 16 and all(1 <= ordinal <= 16 for ordinal in window["refuse"])
    return plan, base


def case_plan(base, window):
    labels = [name for name, n in zip(base["labels"], window["counts"], strict=True) for _ in range(n)]
    return {**base, **window, "labels": labels, "repeats": 1}


def order(base, seed):
    pairs = [(k, a) for k in base["limits"] for a in base["arms"]]
    Random(seed).shuffle(pairs)
    return pairs


def limits(base, window, key):
    return {**base["default_limits"], **base["limits"][key], "refuse": window["refuse"]}


def contrasts(points, comparators):
    result = {}
    for name in comparators:
        diffs = [p["G"]["exact"] - p[name]["exact"] for p in points]
        wins, losses = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
        n = wins + losses
        pvalue = min(1, 2 * sum(comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n)
        result[name] = {"differences": diffs, "median": median(diffs), "wins": wins, "losses": losses,
                        "ties": len(diffs) - n, "p": pvalue, "delta_pp": 100 * sum(diffs) / (16 * len(points)),
                        "extra_alarms": sum(p["G"]["false_alarms"] - p[name]["false_alarms"] for p in points)}
    adjusted = 0
    for i, row in enumerate(sorted(result.values(), key=lambda item: item["p"])):
        adjusted = max(adjusted, min(1, (len(result) - i) * row["p"]))
        row["holm"] = adjusted
        row["met"] = adjusted <= .05 and row["median"] >= 1 and row["extra_alarms"] <= 0
    return result


def inputs():
    paths = [*ROOT.glob("tools/r5_*.py"), *ROOT.glob("tools/r6_*.py"), DESIGN, PROTOCOL]
    paths.extend(ROOT / "tools" / (name + ".py") for name in ("o7_spool", "fault_diagnosis", "trace_report"))
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}


def execute(binary, out, plan, base):
    from tools.r5_capture import capture
    assert digest(binary) == base["gateway_sha256"]
    out.mkdir()
    hashes = inputs()
    validated = read(ROOT / "results/r5-validation-20261214/relay/manifest.json")
    for name in ("r5_sampling.py", "r5_development.py", "r6_oracle.py", "o7_spool.py", "fault_diagnosis.py", "trace_report.py"):
        assert hashes["tools/" + name] == validated[name]
    (out / "inputs.json").write_text(json.dumps(hashes, indent=2) + "\n")
    for i, window in enumerate(plan["windows"]):
        directory = out / str(window["seed"])
        source = directory / "source"
        source.mkdir(parents=True)
        capture(binary, source, DESIGN, case_plan(base, window))
        with (directory / "journal.jsonl").open("x") as log:
            for key, arm in order(base, window["seed"]):
                trial = subprocess.check_output([sys.executable, "-B", "-m", "tools.r5_holdout", str(out),
                                                 "--worker", str(i), key, arm], timeout=25)
                log.write(trial.decode())
                log.flush()
        assert inputs() == hashes
        print("Window finished", window["seed"], flush=True)
    manifest = {p.relative_to(out).as_posix(): digest(p) for p in out.rglob("*") if p.is_file()}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def analyze(directory, plan, base):
    assert read(directory / "inputs.json") == inputs()
    for name, expected in read(directory / "manifest.json").items():
        assert digest(directory / name) == expected
    points, all_ids = {}, set()
    for window in plan["windows"]:
        seed = str(window["seed"])
        source = directory / seed / "source"
        manifest = read(source / "manifest.json")
        assert manifest["design_sha256"] == digest(DESIGN) and manifest["gateway_sha256"] == base["gateway_sha256"]
        for name, expected in manifest["sha256"].items():
            assert digest(source / name) == expected
        groups, ids, reference = observations(source, manifest["warm"])
        assert not all_ids.intersection(ids + manifest["warm"])
        all_ids.update(ids + manifest["warm"])
        truth = read(source / "truth.json")
        assert set(ids) == truth["labels"].keys() and Counter(truth["cases"].values()) == Counter(case_plan(base, window)["labels"])
        audit = defaultdict(bytes)
        for raw in (source / "source.jsonl").read_bytes().splitlines(keepends=True):
            audit[json.loads(raw)["trace_id"]] += raw
        common = {k: manifest[k] for k in SYSTEM if k.startswith(("business_", "gateway_"))}
        results = defaultdict(dict)
        lines = (directory / seed / "journal.jsonl").read_text().splitlines()
        for line, (key, arm) in zip(lines, order(base, window["seed"]), strict=True):
            row = json.loads(line)
            assert row["arm"] == arm and row["budget"] == key
            costs = reconcile(row, limits(base, window, key), groups, ids, reference, audit)
            results[key][arm] = {**common, **costs, **score(row["predictions"], truth["labels"])}
        points[seed] = {k: {"points": vals, "evidence": frontier(vals, EVIDENCE),
                            "system": frontier(vals, SYSTEM)} for k, vals in results.items()}
    totals = {key: {arm: sum(w[key]["points"][arm]["exact"] for w in points.values()) for arm in base["arms"]}
              for key in base["limits"]}
    return {"windows": points, "exact": totals, "primary": contrasts(
            [w["second"]["points"] for w in points.values()], plan["comparators"])}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    task = cli.add_mutually_exclusive_group(required=True)
    task.add_argument("--measure", type=Path)
    task.add_argument("--verify", action="store_true")
    task.add_argument("--worker", nargs=3)
    args = cli.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions required")
    plan, base = design()
    if args.worker:
        index, key, arm = args.worker
        window = plan["windows"][int(index)]
        source = args.output / str(window["seed"]) / "source"
        with tempfile.TemporaryDirectory(prefix="r5-holdout-") as tmp:
            observed = relay(source, read(source / "manifest.json")["warm"], arm, limits(base, window, key), Path(tmp))
            print(json.dumps({"budget": key, "arm": arm, **observed}, separators=(",", ":")))
    else:
        if args.measure:
            execute(args.measure.resolve(strict=True), args.output, plan, base)
        result = analyze(args.output, plan, base)
        report = args.output / "report.json"
        if args.measure:
            with report.open("x") as stream:
                json.dump(result, stream, indent=2)
        else:
            assert read(report) == json.loads(json.dumps(result))
        print(json.dumps({"exact": result["exact"], "primary": result["primary"]}))
