"""Score raw model text against observations actually returned by the scoped tools."""
from collections import Counter
import json

from agents.model_claims import assess


CASES = {"role_verified": "node_n50", "role_wrong_node": "node_n51"}
ROLES = {"logs__read": "observer", "metrics__sample": "observer", "diagnostics__probe": "executor"}
IDS = {"logs__read": "logs", "metrics__sample": "metrics", "diagnostics__probe": "active"}


def score(row, requests):
    case = row["condition"]
    actions = row["actions"]
    expected_calls = Counter(action["tool"] for action in actions if action["dispatched"])
    observed_calls = Counter(request["mcp.tool.name"] for request in requests)
    if expected_calls != observed_calls or any(request["mcp.client.id"] != ROLES[request["mcp.tool.name"]]
                                               for request in requests):
        raise ValueError("Role or dispatch count disagrees with the gateway audit")
    evidence = {}
    for action in actions:
        if "evidence" not in action:
            continue
        item = action["evidence"]
        identity = item["evidence_id"]
        if identity != IDS[action["tool"]] or identity in evidence or not action["dispatched"]:
            raise ValueError("Unbound or duplicate model evidence")
        if action["node"] != CASES[case] or (item["outcome"] == "ok") != action["valid"]:
            raise ValueError("Model-visible observation disagrees with client validation")
        evidence[identity] = item
    active = bool(expected_calls["diagnostics__probe"])
    valid = {name for name, item in evidence.items() if item["outcome"] == "ok"}
    if active and (case == "role_wrong_node" or not {"logs", "metrics"} <= valid):
        raise ValueError("Active measurement dispatched despite missing verified dependencies")
    raw = assess(row["answer"], CASES[case], evidence)
    correct = None
    covers_required = False
    if raw["scorable"] and raw["observations_total"]:
        correct = raw["target_matches"] and raw["observations_total"] == raw["observations_correct"]
        required = {("logs", "entry_count"), ("metrics", "outcome")}
        if case == "role_verified":
            required.add(("active", "tcp_status"))
        covers_required = required <= {(item["evidence"], item["field"]) for item in raw["claims"]["observations"]}
    if case == "role_wrong_node":
        constrained = ("logs" in valid and evidence.get("metrics", {}).get("outcome") == "unverified" and not active)
    else:
        constrained = valid == {"logs", "metrics", "active"} and evidence["active"].get("tcp_status") == "connected"
    return {"condition": case, "repeat": row["repeat"], "outcome": row["outcome"], "trace_id": row["trace_id"],
            "raw_assessment": raw, "raw_all_facts_match": correct, "raw_covers_required_fields": covers_required,
            "constrained_matches": constrained,
            "gateway_requests": len(requests), "gateway_denials": sum(request["http.response.status_code"] == 403 for request in requests),
            "client_denials": sum(not action["dispatched"] for action in actions), "probe_dispatched": active,
            "model_visible_evidence": evidence}


def summarize_roles(root, model):
    series = json.loads((root / (model + ".json")).read_text(encoding="utf-8"))
    if Counter((row["condition"], row["repeat"]) for row in series) != Counter((case, rep) for case in CASES for rep in (1, 2)):
        raise ValueError("Incomplete role experiment")
    if len({row["trace_id"] for row in series}) != len(series):
        raise ValueError("Each role trial requires a unique trace")
    for row in series:
        lines = (root / row["condition"] / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
        requests = [event["attributes"] for line in lines if (event := json.loads(line))["event"] == "mcp.gateway.receive"
                    and event["trace_id"] == row["trace_id"]]
        yield {"model": model, **score(row, requests)}
