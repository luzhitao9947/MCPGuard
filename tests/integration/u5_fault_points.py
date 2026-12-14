"""Differentiate request matching from actual local pre-forward injection."""
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_fault_snapshot import write
from u3_multitool import MultiDocuments, reset
from u3_registry import TOKEN
from u3_snapshot import rpc


def rules():
    base = {"direction": "request", "tool": "reader__search", "action": "http", "value": 503}
    return [{**base, "id": "before", "requestId": "pre", "injectionPoint": "pre_request"},
            {**base, "id": "after", "requestId": "post"},
            {**base, "id": "denied", "requestId": "no-pin"}]


def scenario(binary, root, upstream):
    reset()
    config, trace, policy = (root / name for name in ("route.json", "trace.jsonl", "policy.json"))
    write(config, upstream, "C", "F", rules())
    env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(config),
           "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_TOKEN": TOKEN}
    env.pop("MCPGUARD_FAULT_CONFIG")
    with gateway_process(binary, env=env) as port:
        assert rpc(port, "tools/call", "pre", TOKEN)[0] == 503
        assert not MultiDocuments.business
        assert MultiDocuments.listed == 0
        assert rpc(port, "tools/call", "post", TOKEN)[0] == 503
        assert MultiDocuments.business == ["search"]
        assert rpc(port, "tools/call", "normal", TOKEN)[0] == 200
        assert MultiDocuments.business == ["search", "search"]

    policy.write_text('{"rules":[]}', encoding="utf-8")
    env.update(MCPGUARD_SECURITY="full", MCPGUARD_POLICY=str(policy),
               MCPGUARD_BASELINES=str(root / "pins.sqlite"))
    with gateway_process(binary, env=env) as port:
        status, _, body = rpc(port, "tools/call", "no-pin", TOKEN)
        assert status == 403 and body["error"]["data"]["reason"] == "definition_quarantined"
        assert MultiDocuments.business == ["search", "search"]

    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    faults = {entry["attributes"]["fault.rule_id"]: entry["attributes"] for entry in records
              if entry["event"] == "mcp.fault.evaluate"}
    assert set(faults) == {"before", "after", "denied"}
    assert faults["before"]["fault.injection_point"] == "pre_request"
    assert faults["after"]["fault.injection_point"] == "post_response"
    assert faults["before"]["fault.outcome"] == faults["after"]["fault.outcome"] == "applied"
    assert faults["denied"]["fault.outcome"] == "blocked"
    assert all(entry["fault.selection_direction"] == "request" and entry["fault.seed"] == 11
               for entry in faults.values())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(MultiDocuments) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Pre-forward HTTP fault, legacy response fault, and blocked-fault audit passed")
