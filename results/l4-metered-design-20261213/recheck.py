"""Read-only check of the frozen L4 holdout. Run with the project on PYTHONPATH."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from tools.o7_spool import candidates, collector_rows
from tools.trace_report import read_rows

root = Path(__file__).resolve().parents[1] / 'l4-metered-holdout-20261213-r2'


def read(path):
    return json.loads(path.read_bytes())


manifest = read(root / 'manifest.json')
for name, expected in manifest["sha256"].items():
    path = (root / name).resolve(strict=True)
    assert path.is_relative_to(root) and sha256(path.read_bytes()).hexdigest() == expected
assert manifest["o7_sha256"] == sha256(Path("tools/o7_spool.py").read_bytes()).hexdigest()
assert manifest["runner_sha256"] == sha256(Path("tests/integration/l4_metered.py").read_bytes()).hexdigest()
totals = {}
for seed in (298147, 509923, 674153):
    window = root / str(seed)
    plan = read(window / 'plan.json')
    labels = read(window / 'truth.json')
    assert sorted(Counter(labels["cases"].values()).values()) == [2] * 10
    assert set(plan['ids']) == set(labels['expected']) and len(plan['ids']) == 20
    assert sorted(plan["order"]) == sorted([*"ABCDEFG", "E+"])
    for arm in plan["order"]:
        path = window / arm
        report = read(path / 'report.json')
        tally = totals.setdefault(arm, Counter())
        assert [r['trace'] for r in read(path / 'client.json')] == plan['ids']
        upstream, downstream = read(path / 'ingress.json'), read(path / 'egress.json')
        assert downstream == upstream[:len(downstream)]
        sent = sum(b["bytes"] for b in downstream)
        assert sent == report["second_hop_bytes"] <= 24576 < sent + upstream[len(downstream)]["bytes"]
        assert sum(b["bytes"] for b in upstream) == report["first_hop_bytes"]
        identities = [(s["traceId"], s["spanId"]) for batch in upstream for s in batch["spans"]]
        assert len(set(identities)) == len(identities) == 84
        assert set(t for t, _ in identities) == set(plan["ids"])
        rows = list(collector_rows(downstream))
        if arm == 'F':
            rows.extend(read_rows([path / 'audit.jsonl']))
            assert (path / 'audit.jsonl').stat().st_size == report['audit_bytes']
        guesses = candidates(rows)
        assert guesses == read(path / 'network-predictions.json')
        found = {(g['trace_id'], c['server'], c['boundary']) for g in guesses for c in g['candidates']
                 if c['evidence'] == 'observed'}
        truth = {(t, name, boundary) for t, values in labels["expected"].items() for name, boundary in values}
        healthy = {t for t, values in labels["expected"].items() if not values}
        correct = {g['trace_id'] for g in guesses if g['status'] == 'HEALTHY'} & healthy
        correct |= {t for t in plan['ids'] if t not in healthy and all(r[0] != t for r in truth ^ found)}
        for key, amount in dict(tp=len(found & truth), fp=len(found - truth), fn=len(truth - found),
                                exact=len(correct), false_alarms=len({r[0] for r in found} & healthy)).items():
            assert report["network"][key] == amount
            tally[key] += amount
        for key in ("all", "serialized", "spans"):
            tally[key] += report[key]["exact"]
        for key in ("first_hop_bytes", "second_hop_bytes", "audit_bytes", "cpu_ticks"):
            tally[key] += report[key]
        for key in ("peak_rss_kib", "request_p99_ms", "disk_peak"):
            tally[key] = max(tally[key], report[key])
        assert report["spans"]["spans"] == 48 and report["serialized"]["bytes"] <= 16384
print(json.dumps({"files":len(manifest["sha256"]), "windows":3, "requests":480, "totals":totals}, indent=2))
