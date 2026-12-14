"""Exercise the server-owned authorization tuple with local simulated state changes."""
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m3 import BASE, GOOD_RESULT, MutableDocuments, TOOL, state
from m4 import env_for
from u3_config import rejected
from u3_registry import TOKEN


class SimulatedSink(MutableDocuments):
    applied = []

    def fixture_reply(self, request_id, method, params):
        if method != "tools/call":
            return super().fixture_reply(request_id, method, params)
        type(self).applied.append(params["arguments"])
        self.reply(request_id, result=GOOD_RESULT)


def scenario(binary, root, upstream):
    policy, database, trace = (root / name for name in ("policy.json", "pins.db", "trace.jsonl"))
    allowed = {"operation": "simulate_change", "destination": "local_demo", "dataScope": "demo_records"}
    definition = {**BASE, "inputSchema": {
        "type": "object", "properties": {key: {"type": "string"} for key in allowed},
        "required": list(allowed), "additionalProperties": False}}
    state(definition)
    rule = {"tool": TOOL, **allowed, "maxBytes": 200}

    def save(value):
        policy.write_text(json.dumps({"rules": [], "sinkRules": [value]}), encoding="utf-8")

    save(rule)
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database), "MCPGUARD_TRACE_LOG": str(trace)}
    rejected(binary, env, "0", str(upstream))
    env.update(MCPGUARD_CLIENT_ID="trusted_fixture", MCPGUARD_TENANT_ID="local_tenant")
    rejected(binary, {**env, "MCPGUARD_SECURITY": "pattern"}, "0", str(upstream))
    auth = {"Authorization": "Bearer " + TOKEN}

    def invoke(port, value, headers=auth):
        call = message("tools/call", "change", name=TOOL, arguments=value)
        call["params"]["_meta"].update({"clientId": "claimed_user", "tenantId": "claimed_tenant"})
        return exchange(port, call, headers)

    with gateway_process(binary, upstream, env=env) as port:
        assert invoke(port, allowed, {"Authorization": "Bearer " + "x" * 32})[0] == 401
        for key in allowed:
            code, body = invoke(port, {**allowed, key: "outside_scope"})
            assert code == 403 and body["error"]["data"]["reason"] == "sink_scope_denied"
        assert SimulatedSink.applied == []
        assert invoke(port, allowed)[0] == 200
        assert SimulatedSink.applied == [allowed]
    save({**rule, "maxBytes": 1})
    with gateway_process(binary, upstream, env=env) as port:
        code, body = invoke(port, allowed)
        assert code == 403 and body["error"]["data"]["reason"] == "sink_scope_denied"
        assert SimulatedSink.applied == [allowed]

    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    decisions = [row for row in rows if row["event"] == "mcp.security.sink"]
    assert len(decisions) == 5
    for row in decisions:
        attrs = row["attributes"]
        assert attrs["mcp.client.id"] == "trusted_fixture"
        assert attrs["mcp.tenant.id"] == "local_tenant"
        assert attrs["mcp.tool.name"] == TOOL
        assert attrs["mcp.sink.operation"] == allowed["operation"]
        assert attrs["mcp.sink.destination"] == allowed["destination"]
        assert attrs["mcp.sink.data_scope"] == allowed["dataScope"]
        assert row["trace_id"]
    assert [row["attributes"]["mcp.security.decision"] for row in decisions] == [
        "DENY", "DENY", "DENY", "ALLOW", "DENY"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(SimulatedSink) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Trusted principal, scoped invocation, byte budget, and measured state change passed")
