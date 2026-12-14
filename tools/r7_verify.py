"""Verify the source-to-projection mapping and replay the R7 holdouts offline."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from tools.r7_attribution import EVENTS, WHITELIST, classify
from tools.r7_score import score

ROOT = Path(__file__).resolve().parents[1]


def check(window):
    def read(name):
        return json.loads((window / (name + ".json")).read_bytes())

    data, raw, truth, frozen = (read(name) for name in ("blind", "source", "truth", "frozen"))
    assert [classify(item) for item in data] == read("predictions")
    assert score(window) == read("report")
    assert all(sha256((ROOT / "tools" / (name + ".py")).read_bytes()).hexdigest() == expected
               for name, expected in frozen["classifier"].items())
    assert frozen["window"] == window.name
    issued, accounts, tenants = set(), set(), set()
    for item in data:
        trace = item["trace"]
        scope = raw["scopes"][trace]
        assert all(item[k] == value for k, value in scope.items())
        missing = truth["plan"][trace]["loss"]
        assert item["handoffs"] == ([] if missing == "handoff" else raw["links"].get(trace, []))
        worker = scope["bindings"][1]["identity"][0]
        assert (worker in raw["audits"]) == (window.name != "silent")
        for bind in scope["bindings"]:
            origin, tenant, user, _, _ = bind["identity"]
            issued.add(origin)
            accounts.add(user)
            tenants.add(tenant)
        assert set(item["channels"]) == set(raw["audits"]) - ({worker} if missing == "source" else set())
        for origin, rows in item["channels"].items():
            expected = {}
            for record in raw["audits"][origin]:
                event = record["event"]
                if record["trace_id"] != trace or event not in EVENTS:
                    continue
                if origin == worker and missing in ("terminal", "support") and (
                        (missing == "terminal") == (event == "mcp.gateway.receive")):
                    continue
                expected[record["span_id"]] = record
            assert len(expected) == len(rows) and set(expected) == {r["span_id"] for r in rows}
            for row in rows:
                original = expected[row["span_id"]]
                assert set(row) == {"trace_id", "span_id", "parent_span_id", "event", "attributes", "failed"}
                assert all(row[key] == original[key] for key in row if key != "attributes")
                assert row["attributes"] == {k: v for k, v in original["attributes"].items() if k in WHITELIST}
    assert (len(issued), len(tenants), len(accounts)) == (2, 2, 4)
    if window.name == "censored":
        assert Counter(item["loss"] for item in truth["plan"].values()) == {
            "support": 4, "handoff": 4, "source": 4, "terminal": 4}
    return {"gateways": sorted(issued), "tenants": sorted(tenants), "principals": sorted(accounts),
            "workflows": len(data), "delegations": len(raw["links"]),
            "raw_audit_rows": sum(map(len, raw["audits"].values())),
            "selected_rows": sum(len(rows) for item in data for rows in item["channels"].values()),
            "gateway_sha256": frozen["gateway"]}


def verify(directory):
    for line in (directory / "freeze.sha256").read_text().splitlines():
        expected, name = line.split("  ", 1)
        assert sha256((ROOT / name).read_bytes()).hexdigest() == expected
    summaries = {name: check(directory / name) for name in ("complete", "censored", "silent")}
    for key in ("gateways", "tenants", "principals"):
        identifiers = [value for summary in summaries.values() for value in summary[key]]
        assert len(set(identifiers)) == len(identifiers)
    assert len({item["gateway_sha256"] for item in summaries.values()}) == 1
    return summaries


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    print(json.dumps(verify(cli.parse_args().directory), indent=2))
