"""Exercise the two R5 selectors on the declared local development slice only."""
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from tools.o7_spool import candidates, collector_rows
from tools.r5_sampling import matches_status, select


ROOT = Path(__file__).resolve().parents[1]
DESIGN = ROOT / "results/r5-dev-20261214/design.json"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path, expected):
    if digest(path) != expected:
        raise ValueError(f"changed input: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def score(predictions, labels):
    emitted = {r["trace_id"]: r for r in predictions}
    if len(emitted) != len(predictions) or not emitted.keys() <= labels.keys():
        raise ValueError("ambiguous or unplanned O7 output")
    tp = fp = fn = exact = alarms = abstain = 0
    for trace, truth in labels.items():
        row = emitted.get(trace)
        expected = {tuple(pair) for pair in truth}
        found = {(p["server"], p["boundary"]) for p in row["candidates"]
                 if p["evidence"] == "observed"} if row else set()
        tp += len(found & expected)
        fp += len(found - expected)
        fn += len(expected - found)
        alarms += bool(found) and not expected
        if row:
            abstain += row["status"] == "ABSTAIN"
            exact += expected == found if expected else row["status"] == "HEALTHY"
    return {"requests": len(labels), "exact": exact, "tp": tp, "fp": fp, "fn": fn, "false_alarms": alarms,
            "f1": 2 * tp / (2 * tp + fp + fn) if tp + fp + fn else None,
            "missing": len(labels) - len(emitted), "explicit_abstentions": abstain,
            "coverage": (len(emitted) - abstain) / len(labels)}


def run():
    design = read(DESIGN, "9ae706640a2c09f39b92a9e195cf20ad565ea04a159b1468e0b8e938dbbc35cb")
    old = ROOT / design["history"]
    incoming = ROOT / design["development"]
    history_hash = json.loads((old.parent / "manifest.json").read_text())["sha256"][old.name]
    manifest = json.loads((incoming.parents[1] / "manifest.json").read_text())
    for name, key in (("o7_spool", "o7"), ("fault_diagnosis", "rules"), ("trace_report", "trace_report")):
        if digest(ROOT / "tools" / (name + ".py")) != manifest[key + "_sha256"]:
            raise ValueError("O7 source mismatch")
    prior = defaultdict(list)
    for span in read(old, history_hash):
        prior[span["traceId"]].append(span)
    reference = [s for spans in prior.values() if not matches_status(spans, {2}) for s in spans]
    incoming_hash = manifest["sha256"][incoming.relative_to(incoming.parents[1]).as_posix()]
    measured = read(incoming, incoming_hash)[1:]  # first POST was catalog enrollment
    batches = [{"spans": p["spans"], "bytes": p["bytes"], "accepted": True}
               for p in measured if p["status"] == 200]
    if len(measured) != 10 or len(batches) != 5:
        raise ValueError("unexpected development sample")
    runs = []
    for limits in design["limits"]:
        for policy in design["policies"]:
            kept = select(batches, policy, reference=reference, **limits)
            selected = [b["spans"][0]["traceId"] for b in kept]
            guesses = candidates(collector_rows(kept))
            if not {row["trace_id"] for row in guesses} <= set(selected):
                raise ValueError("diagnosis used unselected traces")
            runs.append({"policy": policy, **limits, "selected": selected, "predictions": guesses,
                         "kept_bytes": sum(b["bytes"] for b in kept), "kept_spans": sum(len(b["spans"]) for b in kept)})
    # First read of any evaluation labels, after every selector and O7 invocation.
    truth_hash = manifest["sha256"]["truth.json"]
    truth = read(incoming.parents[1] / "truth.json", truth_hash)["labels"]
    if {post["trace"] for post in measured} != truth.keys():
        raise ValueError("development request identity mismatch")
    for row in runs:
        row["score"] = score(row["predictions"], truth)
    return {"scope": "development only, original POST sizes, offline selection", "history_spans": len(reference),
            "history_traces": len({s["traceId"] for s in reference}), "received_groups": len(batches),
            "received_bytes": sum(b["bytes"] for b in batches), "received_spans": sum(len(b["spans"]) for b in batches),
            "absent_groups": len(measured) - len(batches), "runs": runs,
            "sha256": {"design": digest(DESIGN), "history": history_hash, "development": incoming_hash,
                       "truth": truth_hash, "o7": manifest["o7_sha256"], "rules": manifest["rules_sha256"],
                       "sampling": digest(ROOT / "tools/r5_sampling.py"), "runner": digest(Path(__file__))}}


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
