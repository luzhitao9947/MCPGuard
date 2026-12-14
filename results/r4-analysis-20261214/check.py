"""Recalculate R4 paired effects from the small archived tables, without raw trace files."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median


root = Path(__file__).resolve().parent


def read(path):
    return json.loads((root / path).read_bytes())


def check():
    manifest = read("manifest.json")
    assert sha256((root / "manifest.json").read_bytes()).hexdigest() == "cf99d7f8427b1fd037ba5a7ed969c9f7d5ce93876af040f6712ce6a2303d852e"
    design, results = read("design.json"), read("primary.json")
    assert (root / "exit.txt").read_text().strip() == "0"
    assert not design["smoke"] and len(design["jobs"]) == 12
    totals, contrasts = defaultdict(Counter), defaultdict(list)
    charges = []
    for name in ["design.json", "primary.json", *(str(j["seed"]) + "/paired.json" for j in design["jobs"])]:
        assert sha256((root / name).read_bytes()).hexdigest() == manifest[name]
    for job in design["jobs"]:
        data = read(str(job["seed"]) + "/paired.json")
        arms = data["arms"]
        assert data["job"] == job and set(arms) == {"sync", "async", "fixed4", "critical4"}
        assert len({a["plan_sha256"] for a in arms.values()}) == 1
        for arm, row in arms.items():
            assert row["sent"] == row["planned"] == job["rate"] * job["seconds"]
            assert row["generated"] >= row["accepted"] >= row["buffered"] >= row["attempted"] >= row["confirmed"]
            assert row["critical_generated"] == (row["critical_confirmed"] + row["critical_unknown"] +
                                                   row["budget_critical"] + sum(row["critical_losses"].values()))
            charge = row["traffic"]["bytes"]
            for view in ("seconds", "phases"):
                assert sum(bucket["bytes"] for bucket in row["traffic"][view].values()) == charge
            assert charge <= job["limit"] == 262144
            charges.append(charge)
            totals[job["profile"] + "/" + arm].update(critical_generated=row["critical_generated"],
                critical_confirmed=row["critical_confirmed"], planned=row["planned"], complete=row["complete"], bytes=charge)
        for candidate, control in (("critical4", "fixed4"), ("async", "sync"), ("fixed4", "async")):
            x, y = arms[candidate], arms[control]
            for field, value in (
                    ("critical", x["critical_confirmed"] / x["critical_generated"] - y["critical_confirmed"] / y["critical_generated"]),
                    ("groups", x["complete"] / x["planned"] - y["complete"] / y["planned"]),
                    ("goodput", x["goodput"] / y["goodput"] - 1), ("p99", x["p99_us"] / y["p99_us"] - 1),
                    ("wire_bytes", x["traffic"]["bytes"] - y["traffic"]["bytes"])):
                contrasts[job["profile"], candidate, field].append(value)
    pooled = read("totals.json")
    for name, row in totals.items():
        for key, n in row.items():
            assert pooled[name][key] == n
    for (profile, arm, field), samples in contrasts.items():
        assert results[profile][arm][field] == {"paired": samples, "median": median(samples)}
    primary = results["slow"]["critical4"]
    assert results["criterion_met"] == (primary["critical"]["median"] >= .03 and primary["groups"]["median"] >= -.02
                                        and primary["goodput"]["median"] >= -.02 and primary["p99"]["median"] <= .10)
    return {"verified_tables": 14, "arms": len(charges), "sent": sum(r["planned"] for r in totals.values()),
            "byte_range": [min(charges), max(charges)], "criterion_met": results["criterion_met"]}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    print(json.dumps(check()))
