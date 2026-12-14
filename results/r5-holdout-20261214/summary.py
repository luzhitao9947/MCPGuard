"""Independent aggregate from per-request decisions without importing study code."""
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from statistics import median


root = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def verify():
    report = read(root / "report.json")
    assert (root / "launch/exit.txt").read_text().strip() == "0"
    manifest = read(root / "manifest.json")
    for name, expected in manifest.items():
        assert sha256((root / name).read_bytes()).hexdigest() == expected
    design = read(root.parent / "r5-holdout-design-20261214/protocol.json")
    validation = read(root.parent / "r5-validation-design-20261214/protocol.json")
    totals, metrics = defaultdict(Counter), defaultdict(Counter)
    pairs, identities, runs = [], set(), 0
    for window in design["windows"]:
        seed = str(window["seed"])
        path = root / seed
        labels = read(path / "source/truth.json")
        assert not identities.intersection(labels["labels"]) and len(labels["labels"]) == 16
        identities.update(labels["labels"])
        expected = set(product(validation["limits"], validation["arms"]))
        points = {}
        for line in (path / "journal.jsonl").read_text().splitlines():
            row = json.loads(line)
            key, arm = row["budget"], row["arm"]
            expected.remove((key, arm))
            runs += 1
            counts = Counter()
            for hop in ("first", "second"):
                counts[hop] = sum(r["bytes"] for r in row[hop])
                assert counts[hop] <= validation["limits"][key].get(hop, validation["default_limits"][hop])
            first = {r["trace"]: r for r in row["first"] if r["http"] == 200}
            assert all(first[r["trace"]] == r for r in row["second"])
            answers = {v["trace_id"]: v for v in row["predictions"]}
            assert len(answers) == len(row["predictions"]) and answers.keys() <= labels["labels"].keys()
            for ident, target in labels["labels"].items():
                predicted = answers.get(ident, {})
                wanted = {tuple(t) for t in target}
                found = {(p["server"], p["boundary"]) for p in predicted.get("candidates", [])
                         if p["evidence"] == "observed"}
                counts.update(tp=len(found & wanted), fp=len(found - wanted), fn=len(wanted - found))
                if (wanted == found and wanted) or (not wanted and predicted.get("status") == "HEALTHY"):
                    counts["exact"] += 1
                    counts["fault_exact" if wanted else "normal_exact"] += 1
                    counts[labels["cases"][ident]] += 1
            point = report["windows"][seed][key]["points"][arm]
            for field in ("exact", "tp", "fp", "fn"):
                assert point[field] == counts[field]
            totals[key][arm] += counts["exact"]
            if key == "second":
                metrics[arm].update(counts)
                points[arm] = counts["exact"]
        assert not expected
        pairs.append(points)
    assert totals == report["exact"]
    for name in design["comparators"]:
        diffs = [p["G"] - p[name] for p in pairs]
        signs = [1 if d > 0 else -1 for d in diffs if d]
        tail = sum(abs(sum(seq)) >= abs(sum(signs)) for seq in product((-1, 1), repeat=len(signs)))
        row = report["primary"][name]
        assert row["differences"] == diffs and median(diffs) == row["median"] and row["p"] == tail / 2**len(signs)
    adjusted = 0
    for index, row in enumerate(sorted(report["primary"].values(), key=lambda r: r["p"])):
        adjusted = min(1, max(adjusted, row["p"] * (len(design["comparators"]) - index)))
        assert row["holm"] == adjusted
    for values in metrics.values():
        values["micro_f1"] = 2 * values["tp"] / (2 * values["tp"] + values["fp"] + values["fn"])
    return {"files": len(manifest), "requests": len(identities), "rows": runs, "exact": totals, "second": metrics}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    print(json.dumps(verify(), indent=2))
