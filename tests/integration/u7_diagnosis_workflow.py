"""Drive the diagnostic DAG through C MCP using real data sources."""
from contextlib import ExitStack, closing, contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
from threading import Barrier, Thread
import time

from m1 import gateway_process
from m4 import env_for
from agents.diagnosis_workflow import workflow
from agents.replay import record, replay
from servers.network_diagnostics import DiagnosticServer, LIMIT, MeasurementHandler
from u3_registry import entry, publish


class ObservedServer(DiagnosticServer):
    gate = None
    delay = 0

    def run_tool(self):
        if self.gate:
            self.gate.wait(2)
        if self.delay:
            time.sleep(self.delay)
        return super().run_tool()


@contextmanager
def running(server):
    with server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def scenario(binary, root, *, workflow_only=False):
    log = root / "events.json"
    log.write_text(json.dumps([{"node": "demo_node", "severity": "warning", "message": "Controlled fixture"}]),
                   encoding="utf-8")
    with ExitStack() as stack:
        listener = stack.enter_context(closing(socket.socket()))
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(1)
        logs = stack.enter_context(running(ObservedServer(0, "logs", "demo_node", log=log)))
        metrics = stack.enter_context(running(ObservedServer(0, "metrics", "demo_node")))
        active = stack.enter_context(running(ObservedServer(0, "active", "demo_node", target=listener.getsockname()[1])))
        route = root / "routes.json"
        publish(route, entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
                entry("diagnostics", active.server_port, "probe"))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_METRICS": "on",
               "MCPGUARD_TRACE_LOG": str(root / "gateway.jsonl")}
        port = stack.enter_context(gateway_process(binary, env=env))
        metrics.target = port
        logs.gate = metrics.gate = Barrier(2)
        result = workflow(port, "demo_node", task_id="complete")
        (root / "workflow.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        logs.gate = metrics.gate = None
        assert result["outcome"] == "complete" and result["tcp_status"] == "connected", result
        assert result["dependency_graph"]["active"] == ["logs", "metrics"]
        assert result["steps"]["logs"]["data"]["provenance"] == "fixture"
        assert result["steps"]["metrics"]["data"]["provenance"] == "observed"
        assert result["steps"]["active"]["data"]["provenance"] == "observed"
        with closing(listener.accept()[0]):
            pass
        if workflow_only:
            return
        plan = record(result)
        assert "Controlled fixture" not in json.dumps(plan) and "data" not in json.dumps(plan)
        repeated = replay(port, plan)
        assert repeated["remaining"] == 0 and [item["status"] for item in repeated["operations"]] == [200] * 3
        with closing(listener.accept()[0]):
            pass
        modified = {**plan, "operations": [{"step": "raw_command", "sequence": 1, "attempt": 1}]}
        try:
            replay(port, modified)
        except ValueError:
            pass
        else:
            raise AssertionError("Replay accepted an unmanaged operation")

        sample = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), MeasurementHandler)))
        active.target, active.http_measure = sample.server_port, True
        measured = workflow(port, "demo_node", task_id="measured")["steps"]["active"]["data"]
        assert measured["transfer_bytes"] == LIMIT and measured["transfer_us"] > 0
        assert measured["http_latency_us"] > 0

        rejected = workflow(port, "outside", task_id="rejected")
        assert rejected["outcome"] == "degraded" and rejected["tcp_status"] == "unknown"
        assert all(step["attempts"][0]["status"] == 403 for step in rejected["steps"].values())

        logs.log = root / "missing.json"
        retry = workflow(port, "demo_node", retries=1, task_id="retry")
        assert retry["outcome"] == "degraded" and retry["tcp_status"] == "connected"
        assert len(retry["steps"]["logs"]["attempts"]) == 2
        assert sum(len(item["attempts"]) for item in retry["steps"].values()) == 4

        logs.delay = metrics.delay = 0.5
        started = time.monotonic()
        limited = workflow(port, "demo_node", timeout=0.15, retries=1, task_id="deadline")
        elapsed = time.monotonic() - started
        assert elapsed < 0.45 and limited["outcome"] == "degraded", (elapsed, limited)
        assert not limited["steps"]["active"]["attempts"]


if __name__ == "__main__":
    if len(sys.argv) == 3:
        root = Path(sys.argv[2])
        root.mkdir()
        scenario(sys.argv[1], root)
    else:
        with tempfile.TemporaryDirectory() as directory:
            scenario(sys.argv[1], Path(directory))
    print("Parallel DAG, real metrics and TCP, scoped rejection, retry budget and deadline passed")
