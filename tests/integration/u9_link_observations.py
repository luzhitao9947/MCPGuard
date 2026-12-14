"""Compare trace-only observations with isolated link counters without passing fault profiles."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from u9_unknown_transport import ROOT, project, save
from tools.v2_archive import sha


def report(root, output):
    samples, labels = [], []
    for name in ("delay-timeout", "loss-window"):
        raw = json.loads((root / (name + ".json")).read_text(encoding="utf-8"))
        request = raw["faulted"]
        kind = "path_loss_observed" if name == "loss-window" else "transfer_timeout"
        assert request["status"] == 504 and raw["recovered"]["status"] == 200, raw
        span_file = root / (name + ".jsonl")
        spans = [json.loads(line) for line in span_file.read_text(encoding="utf-8").splitlines()]
        row = project(spans, [{"case": request["trace_id"], "http": {"status": request["status"],
                                                                   "elapsed_ms": request["elapsed_ms"]}}])[0]
        drops = sum(queue.get("drops", 0) for queue in raw["qdisc_after"]) - sum(
            queue.get("drops", 0) for queue in raw["qdisc_before"])
        assert (drops > 0) == (name == "loss-window"), (name, drops)
        row["network"] = {"exclusive_window": True, "drops": drops}
        samples.append(row)
        labels.append({"case": request["trace_id"], "scenario": name, "visible_type": kind})

    output.mkdir()
    observed = output / "observed.json"
    save(observed, samples)
    comparison = {}
    for level in ("O3-v2", "O3-v3"):
        predictions = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
            str(observed), "--level", level], cwd=ROOT, text=True, timeout=5))
        comparison[level] = predictions
    assert [row["type"] for row in comparison["O3-v2"]] == ["transfer_timeout", "transfer_timeout"]
    assert [row["type"] for row in comparison["O3-v3"]] == [row["visible_type"] for row in labels]
    save(output / "scenarios.json", labels)
    save(output / "comparison.json", comparison)
    save(output / "manifest.json", {"source_sha256": {p.name: sha(p) for p in sorted(root.iterdir()) if p.is_file()},
        "classifier_sha256": sha(ROOT / "tools/fault_diagnosis.py"), "sha256": {p.name: sha(p) for p in sorted(output.iterdir())}})
    return comparison


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    print(json.dumps(report(args.source.resolve(strict=True), args.output.resolve())))
