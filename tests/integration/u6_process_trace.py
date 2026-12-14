"""Prove Agent, C gateway, and independent MCP server share real parent spans."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile

from m1 import gateway_process
from m4 import env_for


ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def launch_documents(env):
    with subprocess.Popen([sys.executable, "-B", "-m", "servers.documents", "--port", "0"],
                          cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert select.select([child.stdout], [], [], 12)[0]
            line = child.stdout.readline().strip()
            assert line.startswith("documents listening on "), line
            yield int(line.rsplit(" ", 1)[-1])
        finally:
            child.terminate()
            child.wait(timeout=6)


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def scenario(binary, root):
    agent_trace, gateway_trace, server_trace = (root / name for name in ("agent.jsonl", "gateway.jsonl", "server.jsonl"))
    env = env_for("", "off")
    with launch_documents({**env, "MCPGUARD_PY_TRACE_LOG": str(server_trace)}) as upstream, \
            gateway_process(binary, upstream, env={**env, "MCPGUARD_TRACE_LOG": str(gateway_trace)}) as port:
        response = subprocess.check_output(
            [sys.executable, "-B", "-c", "import json,sys; from agents.deterministic import scenario; "
             "print(json.dumps(scenario(int(sys.argv[1]))))", str(port)],
            cwd=ROOT, env={**env, "MCPGUARD_PY_TRACE_LOG": str(agent_trace)}, text=True, timeout=8)
        assert json.loads(response)["hits"][0]["id"] == "DOC-001"

    agent, gateway, server = (rows(path) for path in (agent_trace, gateway_trace, server_trace))
    by_id = {record["span_id"]: record for record in [*agent, *gateway, *server]}
    workflow = next(row for row in agent if row["event"] == "mcp.agent.workflow")
    assert all(row["trace_id"] == workflow["trace_id"] for row in by_id.values())
    incoming = [row for row in gateway if row["event"] == "mcp.gateway.receive"]
    assert len(incoming) == 3
    for row in incoming:
        client = by_id[row["parent_span_id"]]
        step = by_id[client["parent_span_id"]]
        assert client["event"] == "mcp.agent.client" and step["event"] == "mcp.agent.step"
        assert step["parent_span_id"] == workflow["span_id"]
        assert client["attributes"]["mcp.method"] == row["attributes"]["mcp.method"]

    executions = [row for row in server if row["event"] == "mcp.tool.execute"]
    assert len(executions) == 1
    child = executions[0]
    assert not child["failed"] and child["attributes"]["mcp.tool.name"] == "search"
    receives = [row for row in server if row["event"] == "mcp.server.receive"]
    assert len(receives) == 2
    for row in receives:
        transfer = by_id[row["parent_span_id"]]
        assert transfer["event"] == "mcp.upstream.request"
        assert by_id[transfer["parent_span_id"]]["event"] == "mcp.gateway.receive"
        assert row["attributes"]["mcp.trace.carriers_match"]
        assert row["attributes"]["http.response.status_code"] == 200
    assert by_id[child["parent_span_id"]]["attributes"]["mcp.method"] == "tools/call"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    print("Dedicated Agent, gateway and MCP server shared trace IDs, parents and dual carriers")
