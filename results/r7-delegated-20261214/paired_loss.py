"""Enumerate missing supports for two previously observed development requests."""
from collections import Counter
from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1]))
from tools.r7_attribution import ROOT as TERMINAL, project
from tools.r7_terminal_guard import guarded


def read(name):
    return json.loads((ROOT / "development-2" / (name + ".json")).read_bytes())


def check():
    source, truth = read("source"), read("truth")
    samples = []
    counts = {k: {"base": Counter(), "guarded": Counter()} for k in range(3)}
    expected = {"catalog": "catalog_gate", "output": "response_policy"}
    for sample in read("blind"):
        trace = sample["trace"]
        kind = truth["plan"][trace]["case"]
        if kind not in expected:
            continue
        worker = sample["bindings"][1]["identity"][0]
        rows = sample["channels"][worker]
        root = next(row for row in rows if row["event"] == TERMINAL)
        facts = next(row["attributes"] for row in source["audits"][worker]
                     if row["trace_id"] == trace and row["span_id"] == root["span_id"])
        extra = {k: facts[k] for k in ("mcp.tool.outcome", "mcp.response.commit") if k in facts}
        supports = [row["span_id"] for row in rows if row["event"] != TERMINAL]
        for size in range(3):
            for lost in combinations(supports, size):
                case = deepcopy(sample)
                remaining = [r for r in case["channels"][worker] if r["span_id"] not in lost]
                case["channels"][worker] = remaining
                base = project(case)
                next(row for row in remaining if row["event"] == TERMINAL)["attributes"].update(extra)
                revised = guarded(case)
                assert base.get("decision_gateway") == revised.get("decision_gateway")
                for name, result in (("base", base), ("guarded", revised)):
                    phase = result.get("inferred_cause")
                    counts[size][name]["abstain" if phase is None else "correct" if phase == expected[kind] else "wrong"] += 1
                samples.append({"trace": trace, "lost": lost, "expected": expected[kind], "additional_fields": extra,
                                "base": base.get("inferred_cause"), "guarded": revised.get("inferred_cause")})
    assert len(samples) == 23
    print(json.dumps({"phase_scores": counts, "samples": samples}, indent=2))


if __name__ == "__main__":
    check()
