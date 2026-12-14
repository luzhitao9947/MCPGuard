"""Exercise model protocol adapter using an explicit provider fixture and real MCP services."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile

from m1 import gateway_process
from m4 import env_for
from agents.model_adapter import ModelProvider, model_workflow, plan_calls
from agents.replay import replay
from servers.network_diagnostics import DiagnosticServer, MeasurementHandler
from u3_registry import entry, publish
from u7_diagnosis_workflow import running


class ProviderFixture(BaseHTTPRequestHandler):
    requests = []
    summary = "Fixture adapter summary"

    def log_message(self, *_):
        pass

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        call = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(call)
        if len(type(self).requests) == 1:
            answer = {"tool_calls": [
                {"id": f"fixture-{index}", "type": "function", "function": {
                    "name": name, "arguments": '{"node":"demo_node"}'}}
                for index, name in enumerate(("logs__read", "metrics__sample", "diagnostics__probe"))]}
        else:
            assert "untrusted log text" not in json.dumps(call)
            answer = {"content": type(self).summary}
        wire = json.dumps({"choices": [{"message": answer}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)


def scenario(binary, root):
    log = root / "logs.json"
    log.write_text('[{"node":"demo_node","severity":"warning","message":"untrusted log text"}]', encoding="utf-8")
    ProviderFixture.requests.clear()
    with ExitStack() as stack:
        fixture = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), MeasurementHandler)))
        provider = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), ProviderFixture)))
        logs = stack.enter_context(running(DiagnosticServer(0, "logs", "demo_node", log=log)))
        metrics = stack.enter_context(running(DiagnosticServer(0, "metrics", "demo_node")))
        active = stack.enter_context(running(DiagnosticServer(0, "active", "demo_node", target=fixture.server_port)))
        path = root / "routes.json"
        publish(path, entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
                entry("diagnostics", active.server_port, "probe"))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(path), "MCPGUARD_METRICS": "on"}
        port = stack.enter_context(gateway_process(binary, env=env))
        metrics.target = port
        client = ModelProvider("local", f"http://127.0.0.1:{provider.server_port}/v1", "interface-fixture")
        result = model_workflow(client, port, "demo_node")
        assert result["outcome"] == "complete" and len(ProviderFixture.requests) == 2
        assert [entry["status"] for entry in result["operations"]] == [200, 200, 200]
        assert all(item["status"] == 200 for item in replay(port, result["replay_plan"])["operations"])
    try:
        plan_calls({"tool_calls": [{"id": "bad", "type": "function",
                   "function": {"name": "unmanaged", "arguments": "{}"}}]}, "demo_node", [])
    except RuntimeError:
        pass
    else:
        raise AssertionError("Unmanaged model tool was accepted")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        scenario(sys.argv[1], Path(tmp))
    print("Provider contract, gateway-only model tool dispatch and replay plan passed")
