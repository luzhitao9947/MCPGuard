"""Verify distinct observer and executor principals with real loopback tools."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile

from m1 import gateway_process
from agents.deterministic import exchange, message
from agents.diagnosis_workflow import STEPS, workflow
from m4 import env_for
from s2_principals import ALPHA, BETA, principal, write
from servers.network_diagnostics import DiagnosticServer, MeasurementHandler
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u7_diagnosis_workflow import running


class Counted(DiagnosticServer):
    dispatches = []

    def run_tool(self):
        self.dispatches.append(self.role)
        return super().run_tool()


def verify(binary, output, root):
    log, routes, policy, auth, audit = (output / filename for filename in
                                      ("fixture-logs.json", "routes.json", "policy.json", "auth.json", "audit.jsonl"))
    baseline = root / "pins.sqlite"
    write(log, [{"node": "demo_node", "severity": "warning", "message": "synthetic-link-degradation"}])
    write(policy, {"rules": []})
    write(auth, {"authorization_generation": "roles", "principals": [
        principal("observer", "monitoring", ALPHA, [STEPS["logs"], STEPS["metrics"]], False),
        principal("executor", "diagnostics", BETA, [STEPS["active"]], False)]})

    with ExitStack() as stack:
        target = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), MeasurementHandler)))
        logs = stack.enter_context(running(Counted(0, "logs", "demo_node", log=log)))
        metrics = stack.enter_context(running(Counted(0, "metrics", "demo_node", token=TOKEN)))
        active = stack.enter_context(running(Counted(0, "active", "demo_node", target=target.server_port)))
        publish(routes, entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
                entry("diagnostics", active.server_port, "probe"))
        env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_ROUTE_CONFIG": str(routes),
               "MCPGUARD_METRICS": "on", "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_PRINCIPALS_FILE": str(auth), "MCPGUARD_TRACE_LOG": str(audit)}
        port = stack.enter_context(gateway_process(str(binary), env=env))
        metrics.target = port
        for token in (ALPHA, BETA):
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + token})[0] == 200
        for tool in STEPS.values():
            approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])

        for token, tool in ((ALPHA, STEPS["active"]), (BETA, STEPS["logs"]), (BETA, STEPS["metrics"])):
            payload = message("tools/call", "wrong-role", name=tool, arguments={"node": "demo_node"})
            assert exchange(port, payload, {"Authorization": "Bearer " + token})[0] == 403
        assert Counted.dispatches == []

        complete = workflow(port, "demo_node", token=ALPHA, executor_token=BETA, task_id="role-complete", retries=0)
        assert complete["outcome"] == "complete" and complete["tcp_status"] == "connected", complete
        logs.log = root / "missing-fixture-logs.json"
        degraded = workflow(port, "demo_node", token=ALPHA, executor_token=BETA, task_id="role-degraded", retries=0)
        assert degraded["outcome"] == "degraded" and degraded["tcp_status"] == "connected", degraded
        assert degraded["steps"]["logs"]["data"] is None and degraded["steps"]["metrics"]["data"]
        assert Counted.dispatches.count("active") == 2

    actor_by_tool = {}
    for row in read_rows([audit]):
        fields = row["attributes"]
        if row["event"] == "mcp.gateway.receive" and fields.get("http.response.status_code") == 200:
            tool = fields.get("mcp.tool.name")
            if tool in STEPS.values():
                actor_by_tool.setdefault(tool, set()).add(fields["mcp.client.id"])
    assert actor_by_tool == {STEPS["logs"]: {"observer"}, STEPS["metrics"]: {"observer"}, STEPS["active"]: {"executor"}}
    report = {"complete": complete, "degraded": degraded, "wrong_role_rejections": 3,
              "actual_source_dispatches": Counted.dispatches, "actors": {tool: sorted(actors) for tool, actors in actor_by_tool.items()}}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "workflow_sha256": digest(Path(__file__).parents[2] / "agents/diagnosis_workflow.py"),
        "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps({"outcomes": [complete["outcome"], degraded["outcome"]], "rejected": 3, "actors": report["actors"]}))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s10-role-workflow-") as temp:
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root)
