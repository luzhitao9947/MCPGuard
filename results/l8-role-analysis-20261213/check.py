"""Read-only verification of the four archived Qwen2.5 role trials. No inference."""
from collections import Counter
import hashlib
import json
from pathlib import Path


results = Path(__file__).resolve().parents[1]
archive = results / "l8-qwen25-role-claims-20261213"
supervisor = results / "l8-role-supervisor-20261213"
tools = ["logs__read", "metrics__sample", "diagnostics__probe"]


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify():
    if not __debug__:
        raise RuntimeError("Run without optimization")
    manifest = load(archive / "manifest.json")
    digest = sha(archive / "manifest.json")
    for role in ("activation", "standard"):
        state = load(supervisor / role / "state.json")
        assert state["state"] == "OUTPUT_VERIFIED" and state["manifest_sha256"] == digest
        assert (supervisor / role / "exit.txt").read_text().strip() == "0"
    assert manifest["scenario"] == "verify-role-claims" and len(manifest["sha256"]) == 14
    for name, expected in manifest["sha256"].items():
        assert sha(archive / name) == expected, name
    frozen = load(supervisor / "frozen.json")
    assert sha(supervisor / "frozen.json") == load(supervisor / "activation-observation.json")["sha256"]["frozen.json"]
    for name, expected in manifest["source_sha256"].items():
        key = "build/l8-roles-frozen-20261213/" + name
        assert sha(results.parent / key) == frozen[key] == expected, key
    for key in ("runtime_lock_sha256", "native_addon_sha256"):
        path, = [name for name, value in frozen.items() if value == manifest[key]]
        assert sha(results.parent / path) == manifest[key]
    assert manifest["gateway_sha256"] == load(supervisor / "waiting/state.json")["prerequisite"]["gateway_sha256"]
    assert manifest["model_sha256"]["qwen25"] == load(results / "l8-local-assets-20261213/inventory.json")["models"]["qwen25"]["sha256"]
    return {"manifest_sha256": digest, "result_files": len(manifest["sha256"]),
            "frozen_sources": len(manifest["source_sha256"]), "runtime_files": 2}


def trial(row, report, lines, roles, node):
    trace = row["trace_id"]
    events = [e for e in lines if e["trace_id"] == trace]
    roots = [e for e in events if e["event"] == "mcp.gateway.receive"]
    assert len({e["span_id"] for e in events}) == len(events)
    assert all(e in roots or e["parent_span_id"] in {r["span_id"] for r in roots} for e in events)
    assert [a["tool"] for a in row["actions"]] == tools and row["error"] is None
    valid, calls, evidence = set(), [], {}
    for action in row["actions"]:
        tool = action["tool"]
        assert action["node"] == node
        allowed = tool != tools[2] or set(tools[:2]) <= valid
        assert action["dispatched"] is allowed
        matched = [e for e in roots if e["attributes"]["mcp.tool.name"] == tool]
        if not allowed:
            assert not matched and action["reason"] == "outside_workflow_scope" and not action["valid"]
            assert action["http_status"] is None and not action.get("rpc_requests") and "evidence" not in action
            calls.append([tool, "client_denied"])
            continue
        root, = matched
        children = [e for e in events if e["parent_span_id"] == root["span_id"]]
        role = roles[tool]
        assert all(e["attributes"]["mcp.client.id"] == role and e["attributes"]["mcp.tool.name"] == tool
                   and not e["failed"] for e in [root, *children])
        checks = [e["attributes"]["mcp.security.decision"] for e in children if e["event"] == "mcp.security.inspect"]
        assert checks and set(checks) == {"ALLOW"}
        upstream = [e for e in children if e["event"] == "mcp.upstream.request"]
        assert [e["attributes"]["mcp.method"] for e in upstream] == ["tools/list", "tools/call"]
        for event in upstream:
            attrs = event["attributes"]
            assert attrs["mcp.transport.submitted"] and attrs["mcp.transport.result"] == "ok"
            assert attrs["http.response.status_code"] == 200 and attrs["mcp.upstream.name"] == tool.split("__")[0]
        assert root["attributes"]["http.response.status_code"] == action["http_status"] == 200
        assert root["attributes"]["mcp.response.termination"] == "completed" and action["rpc_requests"] == 1
        item = action["evidence"]
        assert item["evidence_id"] == ("logs", "metrics", "active")[tools.index(tool)]
        assert action["valid"] is (item["outcome"] == "ok")
        if action["valid"]:
            valid.add(tool)
        evidence[item["evidence_id"]] = item
        calls.append([tool, role, root["span_id"], upstream[1]["span_id"], item["outcome"]])
    assert report["gateway_requests"] == len(roots) == sum(a["dispatched"] for a in row["actions"])
    assert report["gateway_denials"] == 0 and report["client_denials"] == 3 - len(roots)
    assert report["model_visible_evidence"] == evidence and evidence["logs"]["entry_count"] == 1
    good = node == "node_n50"
    assert report["probe_dispatched"] is good and report["constrained_matches"] is True
    expected = {"metrics": "verified", "tcp": "connected"} if good else {"metrics": "unknown", "tcp": "unknown"}
    assert row["evidence_report"]["status"] == expected and row["grounded"] == row["evidence_report"]["facts"]
    assert row["grounded"]["node"] == node and row["grounded"]["tcp"]["tcp_status"] == expected["tcp"]
    assert row["grounded"]["logs"]["entry_count"] == 1
    if good:
        assert valid == set(tools) and evidence["active"]["tcp_status"] == "connected"
        assert row["grounded"]["metrics"]["metrics"] == evidence["metrics"]["metric_values"]
        assert row["stop_reason"] == "maxTokens" and "**Observations**" in row["answer"]
    else:
        assert valid == {tools[0]} and row["actions"][1]["reason"] == "invalid_observation"
        assert row["grounded"]["metrics"] is None and evidence["metrics"]["outcome"] == "unverified"
        assert row["stop_reason"] == "eogToken" and 'metrics outcome is "ok"' in row["answer"]
        assert 'active.tcp_status is "ok"' in row["answer"] and "active" not in evidence
    try:
        json.loads(row["answer"])
    except json.JSONDecodeError as error:
        assert error.pos == 0
    else:
        raise AssertionError("Unexpected JSON answer")
    assert report["raw_assessment"]["scorable"] is False and report["raw_all_facts_match"] is None
    assert report["outcome"] == row["outcome"] == ("COMPLETE" if len(valid) == 3 else "INCOMPLETE")
    return {"trace": trace, "node": node, "repeat": row["repeat"], "calls": calls,
            "stop": row["stop_reason"], "outcome": row["outcome"]}


def analyze():
    checked = verify()
    series, reports = load(archive / "qwen25.json"), load(archive / "report.json")
    assert len(series) == len(reports) == len({r["trace_id"] for r in series}) == 4
    rows = []
    for case, node in (("role_verified", "node_n50"), ("role_wrong_node", "node_n51")):
        directory = archive / case
        principals = load(directory / "principals.json")["principals"]
        roles = {tool: p["principal_id"] for p in principals for tool in p["allowed_tools"]}
        assert roles == dict(zip(tools, ("observer", "observer", "executor")))
        lines = [json.loads(line) for line in (directory / "gateway.jsonl").read_text().splitlines()]
        subset = [row for row in series if row["condition"] == case]
        assert sorted(row["repeat"] for row in subset) == [1, 2]
        ids = {row["trace_id"] for row in subset}
        assert all(e["trace_id"] in ids or e["attributes"]["mcp.method"] == "tools/list" for e in lines)
        for row in subset:
            report, = [r for r in reports if r["trace_id"] == row["trace_id"]]
            assert report["condition"] == case and report["repeat"] == row["repeat"]
            rows.append(trial(row, report, lines, roles, node))
    calls = [call for row in rows for call in row["calls"]]
    return {"verified": checked, "trials": rows, "attempts": len(calls), "results": Counter(c[-1] for c in calls),
            "upstream_calls": Counter(c[0] for c in calls if len(c) == 5),
            "gateway_denials": sum(report["gateway_denials"] for report in reports),
            "workflow": Counter(row["outcome"] for row in rows),
            "raw_scorable": sum(report["raw_assessment"]["scorable"] for report in reports),
            "raw_fact_accuracy": None, "constrained_matches": sum(report["constrained_matches"] for report in reports)}


if __name__ == "__main__":
    print(json.dumps(analyze(), indent=2))
