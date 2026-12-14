"""Verify observed retry, fallback and data edges from a real recovery workflow."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from servers.operations import OperationsHandler
from tools.trace_report import propagation_graph, read_rows, summarize


ROOT = Path(__file__).resolve().parents[2]


def scenario(binary, root):
    fault, gateway, agent = (root / name for name in ("fault.json", "gateway.jsonl", "agent.jsonl"))
    fault.write_text(json.dumps({"rules": [
        {"id": f"fail_{attempt}", "requestId": f"demo-compute-{attempt}",
         "direction": "response", "action": "http", "value": 503}
        for attempt in (1, 2)]}), encoding="utf-8")
    env = env_for(fault)
    with documents_server() as docs, documents_server(OperationsHandler) as ops, gateway_process(
            binary, docs, ops, env={**env, "MCPGUARD_TRACE_LOG": str(gateway)}) as port:
        output = subprocess.check_output([sys.executable, "-B", "-m", "agents.recovery", str(port),
                                          "--recover", "--task-id", "demo"], cwd=ROOT,
                                         env={**env, "MCPGUARD_PY_TRACE_LOG": str(agent)}, text=True, timeout=8)
    result = json.loads(output)
    assert result["outcome"] == "degraded" and result["total"] == 3 and len(result["attempts"]) == 3

    graph = propagation_graph(read_rows([agent, gateway]))
    events = {tuple(node["id"]): node["event"] for node in graph["nodes"]}
    def relationships(name):
        return [(events[tuple(edge["source"])], events[tuple(edge["target"])])
                for edge in graph["edges"] if edge["relation"] == name]

    assert relationships("retry") == [("mcp.agent.client", "mcp.agent.client")]
    assert relationships("fallback") == [("mcp.agent.client", "mcp.agent.fallback")]
    assert set(relationships("data_dependency")) == {
        ("mcp.agent.step", "mcp.agent.step"), ("mcp.agent.step", "mcp.agent.fallback")}
    assert len(relationships("span_link")) == 2
    assert relationships("observed_fault_association") == [
        ("mcp.fault.evaluate", "mcp.gateway.receive"),
        ("mcp.fault.evaluate", "mcp.gateway.receive")]
    assert not graph["unresolved"]
    assert summarize(read_rows([gateway]))["observed_failure_amplification"] == 1.0
    partial = propagation_graph(read_rows([gateway]))
    assert len(partial["unresolved"]) == 3


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    print("Observed parent, data, retry, fallback, link and fault-association graph passed")
