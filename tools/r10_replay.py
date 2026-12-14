"""Read-only replay for the 2.4 source ZIP and optional separate raw tier. No gateway or model."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
CANDIDATE = "0b139d254eb41e606eb381405d78f47c4b37f71801f28375942dcffc7706449d"


def read(p):
    return json.loads(p.read_bytes())


def run(*args):
    result = subprocess.run([sys.executable, "-B", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE,
                            timeout=600)
    return result.stdout


def digest(p):
    return sha256(p.read_bytes()).hexdigest()


def scheduling(directory):
    hashes = read(directory / "verification.json")
    assert digest(ROOT / "tools/r3_tables.py") == hashes["tables_sha256"]
    assert digest(RESULTS / "r3-triplets-20261214/manifest.json") == hashes["manifest_sha256"]
    for name, checksum in hashes["sha256"].items():
        assert digest(directory / name) == checksum, name

    def rows(name):
        with (directory / name).open(encoding="utf-8", newline="") as f:
            return [r for r in csv.DictReader(f) if r["window"].startswith("primary-")]

    classes, costs, paired = map(rows, ("classes.csv", "costs.csv", "matched.csv"))
    assert len(costs) == 18 and len({(r["window"], r["policy"]) for r in costs}) == 18
    counts = {}
    for policy in ("disjoint", "branch", "adaptive-branch"):
        arms = [r for r in costs if r["policy"] == policy]
        assert {r["window"] for r in arms} == {"primary-" + str(i) for i in range(6)}
        summary = {key: sum(int(r[key]) for r in arms) for key in ("dispatches", "failed_catalog_reads")}
        for kind in ("all", "fast", "slow", "catalog"):
            series = [r for r in classes if r["policy"] == policy and r["actor"] == "all" and r["kind"] == kind]
            assert len(series) == 6 and all(r["offered"] == r["sent"] for r in series)
            summary[kind] = sum(int(r["completed"]) for r in series)
        assert summary["all"] == sum(summary[k] for k in ("fast", "slow", "catalog"))
        counts[policy] = summary
    old, new = counts["branch"], counts["adaptive-branch"]
    difference = [r for r in paired if r["reference"] == "branch" and r["actor"] == "all" and r["kind"] == "catalog"]
    assert len(difference) == 6
    for field, arm in (("lost", old), ("gained", new)):
        assert sum(int(r["both_ok"]) + int(r[field]) for r in difference) == arm["catalog"]
        counts[field] = sum(int(r[field]) for r in difference)
    assert (old["failed_catalog_reads"], new["failed_catalog_reads"]) == (263, 0)
    assert old["fast"] == new["fast"] == 1728 and old["dispatches"] - new["dispatches"] == 267
    return counts


def replay(raw):
    from tools.r10_accounting_check import check
    res = {}
    res["R1"] = json.loads(run(RESULTS / "r1-tls-design-20261214/verify.py"))
    res["R2"] = {}
    for mode in ("Release", "Debug"):
        folder = RESULTS / ("r4-build-20261214/" + mode + "-r2_accounting")
        manifest = read(folder / "manifest.json")
        assert digest(ROOT / "tests/integration/r2_accounting.py") == manifest["test"]
        assert all(digest(folder / n) == v for n, v in manifest["sha256"].items())
        results = {}
        for name in ("responses", "queue", "full", "restart", "legacy"):
            sample = read(folder / (name + ".json"))
            results[name] = check(sample, read(folder / "receipts.json") if name == "responses" else None)
        assert results["responses"]["network"]["critical_confirmed_range"] == [5, 6]
        assert results["queue"]["network"]["critical_losses"]["producer_queue_full"] == 32
        res["R2"][mode] = results
    res["R3"] = scheduling(RESULTS / "r3-analysis-20261214")
    res["R4"] = json.loads(run(RESULTS / "r4-analysis-20261214/check.py"))
    assert res["R4"] == read(RESULTS / "r4-analysis-20261214/selected-check.json")
    h = RESULTS / "r5-holdout-20261214"
    res["R5"] = json.loads(run("-m", "tools.r5_holdout", h, "--verify"))
    res["R6"] = json.loads(run(h / "summary.py"))
    assert res["R6"] == read(h / "summary.json")
    r7 = RESULTS / "r7-delegated-20261214-r2"
    res["R7"] = json.loads(run("-m", "tools.r7_verify", r7))
    assert res["R7"] == read(r7 / "replay.json")
    with tempfile.TemporaryDirectory() as temp:
        out = Path(temp) / "r8"
        run("-I", ROOT / "tools/r8_audit.py", RESULTS / "r8-development-20261214-r2",
            RESULTS / "r8-validation-20261214", RESULTS / "r8-holdout-20261214", out)
        res["R8"] = read(out / "verification.json")
        assert res["R8"] == read(RESULTS / "r8-analysis-20261214/verification.json")
        assert digest(out / "trials.csv") == digest(RESULTS / "r8-analysis-20261214/trials.csv")
    r9 = RESULTS / "r9-formal-20261214"
    probe = RESULTS / "r9-probes-20261214/supervision2"
    verified = json.loads(run("-m", "tools.r9_receipt", probe / "capture", "--gateway-sha256", CANDIDATE))
    assert verified == read(probe / "replay.json") and verified["state"] == "probe_verified"
    interrupted = read(r9 / "prefix.json")
    assert interrupted["terminal_verified"] is False and interrupted["endurance_verified"] is False
    assert read(r9 / "exit.json")["state"] == "interrupted" and interrupted["gateway"] == CANDIDATE
    assert interrupted["counters"]["sent"] == read(r9 / "checkpoint.json")["sent"]
    res["R9"] = {"probe": verified, "stopped": interrupted}
    res["raw_replay"] = False
    if raw:
        r3 = raw / "results/r3-triplets-20261214"
        assert digest(r3 / "manifest.json") == digest(RESULTS / "r3-triplets-20261214/manifest.json")
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "r3"
            run("tools/r3_tables.py", r3, out)
            assert scheduling(out) == res["R3"]
            assert read(out / "verification.json") == read(RESULTS / "r3-analysis-20261214/verification.json")
        r4 = raw / "results/r4-formal-20261214"
        assert digest(r4 / "manifest.json") == digest(RESULTS / "r4-analysis-20261214/manifest.json")
        run("-m", "tools.r4_paired", r4, "--verify")
        assert json.loads(run("-m", "tools.r4_summary", r4)) == read(RESULTS / "r4-analysis-20261214/totals.json")
        run9 = raw / "results/r9-formal-20261214/capture"
        assert json.loads(run("-m", "tools.r10_prefix", run9)) == interrupted
        res["raw_replay"] = True
    return res


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=lambda x: Path(x).resolve(strict=True), help="separate extracted raw ZIP root")
    print(json.dumps(replay(parser.parse_args().raw), indent=2))
