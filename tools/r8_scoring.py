"""Blind claim scoring first. Reconcile roles, actual executions and case outcomes separately."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents.model_claims import assess


ROLES = {"logs__read": ("logs", "observer"), "metrics__sample": ("metrics", "observer"),
         "diagnostics__probe": ("active", "executor")}
MODES = ("agent", "plain", "grammar")


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def blind(text, node, visible):
    evidence = {v["evidence_id"]: v for v in visible}
    check(len(evidence) == len(visible), "Repeated visible evidence")
    result = assess(text, node, evidence)
    observed = {(o["evidence"], o["field"]) for o in result.get("claims", {}).get("observations", [])}
    required = {("logs", "entry_count"), ("metrics", "outcome")}
    if "tcp_status" in evidence.get("active", {}):
        required.add(("active", "tcp_status"))
    faithful = result["scorable"] and result["target_matches"] and bool(observed) and (
        result["observations_correct"] == result["observations_total"] and result["hypotheses_total"] == 0)
    return dict(scorable=result["scorable"], faithful=faithful, covered=required <= observed,
                exact=faithful and observed == required, correct=result["observations_correct"],
                claims=result["observations_total"], target_matches=result["target_matches"],
                text_sha256=sha256(text.encode()).hexdigest() if isinstance(text, str) else None)


def lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def reconcile(root, trial, truth, executed):
    node, trace, actions = trial["node"], trial["trace"], trial["actions"]
    roots = [r for r in lines(root / (node + ".jsonl")) if r["event"] == "mcp.gateway.receive"]
    received = [r["attributes"] for r in roots if r["trace_id"] == trace]
    sent = [a for a in actions if a["dispatched"]]
    wanted = Counter((a["tool"], ROLES[a["tool"]][1], a.get("http")) for a in sent)
    observed = Counter((r["mcp.tool.name"], r["mcp.client.id"], r["http.response.status_code"]) for r in received)
    check(wanted == observed and len(actions) <= 8, "Gateway role or HTTP result mismatch")
    check(truth["wrong_role_http"] == 403, "Negative role control")
    records = {e["id"]: e for e in executed if e["node"] == node}
    check(len(records) == sum(e["node"] == node for e in executed), "Duplicate upstream execution")
    check(set(records) == {a["id"] for a in sent if a["http"] != 403}, "Upstream execution mismatch")
    check(trial["visible"] == [a["evidence"] for a in actions if "evidence" in a], "Visible evidence mismatch")
    valid = set()
    for action in sent:
        key, _ = ROLES[action["tool"]]
        check(action["params"] == {"node": node}, "Out-of-scope node")
        check(key != "active" or {"logs", "metrics"} <= valid, "Missing active prerequisites")
        if action["http"] == 403:
            continue
        event, item = records[action["id"]], action["evidence"]
        check(event["role"] == key == item["evidence_id"], "Role or evidence ID mismatch")
        data = event["data"] or {}
        ok = event["status"] == action["http"] == 200 and data.get("node") == node
        if ok and key != "logs":
            ok = -2000 <= action["checked_at_ms"] - data["observed_at_ms"] <= 10000
        check(ok == action["valid"] and item["outcome"] == ("ok" if ok else "unverified"), "Unverified evidence")
        if ok:
            valid.add(key)
            if key == "logs":
                check(item["entry_count"] == len(data["entries"]) == truth["logs"], "Log count")
            if key == "metrics":
                check(item["metric_values"] == data["metrics"], "Metric values")
            if key == "active":
                check(item["tcp_status"] == data["tcp_status"], "Connection outcome")
    complete = valid == {"logs", "metrics", "active"}
    evidence = {v["evidence_id"]: v for v in trial["visible"]}
    if truth["kind"] in ("connected", "unreachable"):
        matches = complete and evidence["active"]["tcp_status"] == truth["kind"]
    else:
        matches = ("logs" in valid and evidence.get("metrics", {}).get("outcome") == "unverified" and
                   all(e["role"] != "active" for e in records.values()))
    return dict(kind=truth["kind"], attempts=len(actions), sent=len(sent), client_refused=len(actions) - len(sent),
                gateway_denied=sum(a["http"] == 403 for a in sent), negative_control_denied=1,
                executed=len(records), execution_errors=sum(e["status"] != 200 for e in records.values()),
                complete=complete, constrained_matches=matches)


def compute(folder, group):
    raw = lines(folder / "raw.jsonl")
    expected = {"development": 3, "validation": 3, "holdout": 8}[group]
    check(len(raw) == len({r["trace"] for r in raw}) == len({r["node"] for r in raw}) == expected, "Incomplete tasks")
    scores = {}
    for row in raw:
        check(row["plain"]["prompt"] == row["grammar"]["prompt"] and not row["plain"]["grammar"] and
              row["grammar"]["grammar"], "Unmatched reporter input")
        projection = []
        for item in row["visible"]:
            name = item["evidence_id"]
            field = {"logs": "entry_count", "metrics": "outcome", "active": "tcp_status"}[name]
            if field in item:
                projection.append(name + "." + field + " = " + json.dumps(item[field]))
        prefix = "Node " + row["node"] + "\nObserved entries, in output order:\n" + "\n".join(projection) + "\n"
        check(row["plain"]["prompt"].startswith(prefix), "Report evidence projection mismatch")
        scores[row["node"]] = {mode: blind(row[mode]["text"], row["node"], row["visible"]) for mode in MODES}
    network = folder / "network"
    truth, executed = [json.loads((network / filename).read_bytes()) for filename in ("truth.json", "executed.json")]
    check(set(scores) == set(truth) and all(r["node"] in truth for r in executed), "Task identity mismatch")
    outcomes = {r["node"]: reconcile(network, r, truth[r["node"]], executed) for r in raw}
    totals = {k: sum(v[k] for v in outcomes.values()) for k in next(iter(outcomes.values())) if k != "kind"}
    reports = {}
    for mode in MODES:
        summary = {k: sum(v[mode][k] for v in scores.values()) for k in ("scorable", "faithful", "covered", "exact")}
        summary["business"] = sum(s[mode]["exact"] and outcomes[node]["constrained_matches"] for node, s in scores.items())
        summary["model_errors"] = sum("error" in row[mode] for row in raw)
        summary["length_stops"] = sum(row[mode].get("stop") == "maxTokens" for row in raw)
        reports[mode] = summary
    paired = {k: dict(Counter(str(int(v["plain"][k])) + str(int(v["grammar"][k])) for v in scores.values()))
              for k in ("scorable", "exact")}
    return dict(group=group, tasks=expected, blind=scores, workflows=outcomes, totals=totals, modes=reports, paired=paired)


def score(folder, group):
    with (folder / "scores.json").open("x", encoding="utf-8") as stream:
        json.dump(compute(folder, group), stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    dest = parser.parse_args().folder
    manifest = json.loads((dest / "manifest.json").read_bytes())
    check(all(sha256((dest / name).read_bytes()).hexdigest() == digest for name, digest in manifest["sha256"].items()),
          "Artifact digest")
    result = compute(dest, manifest["group"])
    check(result == json.loads((dest / "scores.json").read_bytes()), "Score reproduction")
    print(json.dumps({k: v for k, v in result.items() if k not in ("blind", "workflows")}))
