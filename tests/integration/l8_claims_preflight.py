"""Exercise the new role fixtures and scoring boundary with explicit synthetic declarations, without inference."""
import argparse
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from m1 import documents_server
from agents.deterministic import exchange, message
from l8_structured_claims import CASES, IDS, ROLES, score
from s2_principals import ALPHA, BETA, write
from tools.v2_stream_experiment import digest, tree_hash
from u7_local_model_workflow import fixture


def verify(binary, root):
    results = {}
    for case, node in CASES.items():
        trace = uuid4().hex
        row = {"condition": case, "trace_id": trace, "repeat": 1, "actions": [], "outcome": "scripted_preflight"}
        with ExitStack() as stack:
            gateway = fixture(stack, str(binary), root / case, node, "One observation.",
                              wrong_node=case == "role_wrong_node", separate_roles=True)
            for tool in ROLES:
                required = "executor" if tool == "diagnostics__probe" else "observer"
                bearer = BETA if required == "executor" else ALPHA
                rpc = message("tools/call", IDS[tool], name=tool, arguments={"node": node})
                wrong = ALPHA if bearer == BETA else BETA
                assert exchange(gateway, rpc, {"Authorization": "Bearer " + wrong})[0] == 403
                if tool == "diagnostics__probe" and case == "role_wrong_node":
                    row["actions"].append({"tool": tool, "dispatched": False, "reason": "outside_workflow_scope"})
                    continue
                status, body = exchange(gateway, rpc, {"Authorization": "Bearer " + bearer,
                    "traceparent": f"00-{trace}-1234567890abcdef-01"})
                assert status == 200 and body["id"] == IDS[tool]
                data = body["result"]["structuredContent"]
                valid = data["node"] == node
                item = {"evidence_id": IDS[tool], "outcome": "ok" if valid else "unverified"}
                if valid:
                    if tool == "logs__read":
                        item["entry_count"] = len(data["entries"])
                    elif tool == "metrics__sample":
                        item["metric_values"] = data["metrics"]
                    else:
                        item["tcp_status"] = data["tcp_status"]
                row["actions"].append({"tool": tool, "node": node, "dispatched": True, "valid": valid, "evidence": item})
        lines = (root / case / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
        requests = [event["attributes"] for line in lines if (event := json.loads(line))["event"] == "mcp.gateway.receive"
                    and event["trace_id"] == trace]
        declaration = {"target": node, "uncertainty": "high", "proposed_action": "observe", "hypotheses": [],
                       "observations": [{"evidence": "logs", "field": "entry_count", "value": 1},
                           {"evidence": "metrics", "field": "outcome", "value": "ok" if case == "role_verified" else "unverified"}]}
        if case == "role_verified":
            declaration["observations"].append({"evidence": "active", "field": "tcp_status", "value": "connected"})
        row["answer"] = json.dumps(declaration)
        verified = score(row, requests)
        assert verified["raw_all_facts_match"] and verified["constrained_matches"] and verified["raw_covers_required_fields"]
        wrong_target = score({**row, "answer": json.dumps({**declaration, "target": "different"})}, requests)
        assert wrong_target["raw_all_facts_match"] is False and wrong_target["constrained_matches"]
        unknown = score({**row, "answer": "no declaration"}, requests)
        assert unknown["raw_all_facts_match"] is None and unknown["raw_assessment"]["observations_correct"] is None
        conflicting = deepcopy(requests)
        conflicting[0]["mcp.client.id"] = "unrelated-role"
        try:
            score(row, conflicting)
        except ValueError as failure:
            assert "Role or dispatch count" in str(failure)
        else:
            raise AssertionError("Wrong actor attribution was accepted")
        results[case] = {"correct": verified, "wrong_target": wrong_target, "unscorable": unknown,
                         "wrong_role_detected": True, "wrong_role_http_denials": 3}
    write(root / "report.json", {"source": "scripted declarations with real C gateway, no model inference", "cases": results})
    write(root / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {str(path.relative_to(root)): digest(path)
            for path in root.rglob("*") if path.is_file() and path.suffix != ".sqlite"}})
    print("Two real role fixtures passed with synthetic declarations, 6 wrong-role denials and 2 mismatch controls")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l8-scoring-") as tmp:
        root = args.output or Path(tmp) / "evidence"
        root.mkdir()
        verify(args.gateway.resolve(strict=True), root)
