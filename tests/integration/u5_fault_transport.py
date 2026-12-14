"""Confirm two actual transport-stage fault points and emergency-stop behavior."""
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


def scenario(binary, root, upstream):
    reset()
    config, trace = root / "routes.json", root / "trace.jsonl"
    write(config, upstream, "A", "F", [
        {"id": stage, "requestId": stage, "direction": "request", "injectionPoint": stage,
         "action": "http", "value": 503} for stage in ("upstream_connect", "response_headers")
    ])
    env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(config), "MCPGUARD_TRACE_LOG": str(trace),
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_CIRCUIT_FAILURES": "1"}
    env.pop("MCPGUARD_FAULT_CONFIG")
    first, second = "ab" * 16, "cd" * 16
    with gateway_process(binary, env=env) as port:
        assert rpc(port, "tools/call", "upstream_connect", TOKEN, first)[0] == 503
        assert MultiDocuments.business == [], MultiDocuments.business
        assert rpc(port, "tools/call", "response_headers", TOKEN, second)[0] == 503
        assert MultiDocuments.business == ["search"], MultiDocuments.business
        assert rpc(port, "tools/call", "normal", TOKEN)[0] == 200
        assert MultiDocuments.business == ["search", "search"]

    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    injection = {row["trace_id"]: row["attributes"] for row in records
                 if row["event"] == "mcp.fault.evaluate"}
    assert set(injection) == {first, second}
    for ident, name in ((first, "upstream_connect"), (second, "response_headers")):
        assert injection[ident]["fault.injection_point"] == name
        assert injection[ident]["fault.outcome"] == "applied"
    outcomes = {row["trace_id"]: row["attributes"] for row in records if row["event"] == "mcp.gateway.receive"}
    assert "mcp.tool.outcome" not in outcomes[first]
    assert outcomes[second]["mcp.tool.outcome"] == "unknown"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(MultiDocuments) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Socket open, real response headers, circuit isolation and outcome semantics passed")
