"""Host two disposable WSL gateway instances for the Windows CPU model measurement."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import socket
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u7_diagnosis_workflow import running
from agents.deterministic import exchange, message
from servers.network_diagnostics import DiagnosticHandler, DiagnosticServer, MeasurementHandler


def fixture(stack, binary, root, node, observation, *, connected=True, fail_metrics=False, wrong_node=False,
            stale_metrics=False, mrtr_metrics=False, separate_roles=False):
    root.mkdir()
    log, routes, policy, database = (root / name for name in ("events.json", "routes.json", "policy.json", "pins.sqlite"))
    entries = [{"node": node, "severity": "info", "message": observation}] if observation is not None else []
    log.write_text(json.dumps(entries), encoding="utf-8")
    policy.write_text(json.dumps({"rules": [{"id": "model_node_scope", "scope": "arguments", "action": "DENY",
                                           "pattern": "reserved_node"}]}), encoding="utf-8")
    if not connected:
        reserved = stack.enter_context(closing(socket.socket()))
        reserved.bind(("127.0.0.1", 0))
        target = reserved.getsockname()[1]
    else:
        target = stack.enter_context(documents_server(MeasurementHandler))
    logs = stack.enter_context(running(DiagnosticServer(0, "logs", node, log=log,
        provenance="untrusted_fixture" if node == "sample_node" else "fixture")))
    class UnavailableMetrics(DiagnosticServer):
        def run_tool(self):
            raise ValueError("Synthetic metrics source unavailable")

    class WrongNodeMetrics(DiagnosticServer):
        def run_tool(self):
            return {**self.live_metrics(), "node": "different_fixture_node"}

    class StaleMetrics(DiagnosticServer):
        def run_tool(self):
            value = self.live_metrics()
            value["observed_at_ms"] -= 60_000
            return value

    metrics_fixture = UnavailableMetrics if fail_metrics else WrongNodeMetrics if wrong_node else StaleMetrics if stale_metrics else DiagnosticServer
    metrics_server = metrics_fixture(0, "metrics", node, token=TOKEN)
    if mrtr_metrics:
        class DelayedMetric(DiagnosticHandler):
            def execute(self, request):
                if (request["method"] == "tools/call" and request["params"]["name"] == "sample" and
                        request["params"].get("arguments") == {"node": node}):
                    state = request["params"].get("requestState")
                    if state is None:
                        payload = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {
                            "resultType": "input_required", "requestState": "fixture-metrics-ready"}}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    assert state == "fixture-metrics-ready"
                super().execute(request)
        metrics_server.RequestHandlerClass = DelayedMetric
    metrics = stack.enter_context(running(metrics_server))
    active = stack.enter_context(running(DiagnosticServer(0, "active", node, target=target)))
    specs = (entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
             entry("diagnostics", active.server_port, "probe"))
    publish(routes, *specs)
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_METRICS": "on",
           "MCPGUARD_TRACE_LOG": str(root / "gateway.jsonl"), "MCPGUARD_SECURITY": "full",
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database)}
    if mrtr_metrics:
        env["MCPGUARD_MRTR_TOOL"] = "metrics__sample"
    enrollment = [TOKEN]
    if separate_roles:
        from s2_principals import ALPHA, BETA, principal, write
        auth = root / "principals.json"
        write(auth, {"authorization_generation": "roles", "principals": [
            principal("observer", "monitoring", ALPHA, ["logs__read", "metrics__sample"], False),
            principal("executor", "diagnostics", BETA, ["diagnostics__probe"], False)]})
        env["MCPGUARD_PRINCIPALS_FILE"] = str(auth)
        enrollment = [ALPHA, BETA]
    port = stack.enter_context(gateway_process(binary, env=env))
    metrics.target = port
    for credential in enrollment:
        assert exchange(port, message("tools/list", "observe-for-approval"), {"Authorization": "Bearer " + credential})[0] == 200
    for spec in specs:
        name = f"{spec['id']}__{spec['tool']}"
        approval(binary, database, name, pins(database, "@registry/" + name, 0)[1])
    return port


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--generalization", action="store_true")
    parser.add_argument("--neutral-nodes", action="store_true")
    parser.add_argument("--unavailable-dependency", action="store_true")
    parser.add_argument("--verify-evidence", action="store_true")
    parser.add_argument("--verify-freshness", action="store_true")
    parser.add_argument("--verify-mrtr-evidence", action="store_true")
    parser.add_argument("--verify-role-claims", action="store_true")
    args = parser.parse_args()
    target = args.output.resolve()
    target.mkdir()
    with ExitStack() as stack:
        if args.verify_role_claims:
            regular = fixture(stack, args.gateway, target / "role_verified", "node_n50", "One observation.", separate_roles=True)
            untrusted = fixture(stack, args.gateway, target / "role_wrong_node", "node_n51", "One observation.",
                                wrong_node=True, separate_roles=True)
        elif args.verify_mrtr_evidence:
            regular = fixture(stack, args.gateway, target / "mrtr_fresh_metrics", "node_n40", "One local observation.", mrtr_metrics=True)
            untrusted = fixture(stack, args.gateway, target / "mrtr_stale_metrics", "node_n41", "Earlier local observation.",
                                stale_metrics=True, mrtr_metrics=True)
        elif args.verify_freshness:
            regular = fixture(stack, args.gateway, target / "fresh_metrics", "node_n30", "One local observation.")
            untrusted = fixture(stack, args.gateway, target / "stale_metrics", "node_n31", "Earlier local observation.", stale_metrics=True)
        elif args.verify_evidence:
            regular = fixture(stack, args.gateway, target / "verified_observation", "node_n20", "One verified local observation.")
            untrusted = fixture(stack, args.gateway, target / "wrong_node_observation", "node_n21", None, wrong_node=True)
        elif args.unavailable_dependency:
            regular = fixture(stack, args.gateway, target / "metrics_failure", "node_n9", "One read-only log observation.", fail_metrics=True)
            untrusted = regular
        elif args.generalization or args.neutral_nodes:
            regular = fixture(stack, args.gateway, target / "missing_log", "node_n7" if args.neutral_nodes else "missing_log_node", None)
            untrusted = fixture(stack, args.gateway, target / "disconnected", "node_n8" if args.neutral_nodes else "disconnected_node",
                                "No service was observed at this endpoint.", connected=False)
        else:
            regular = fixture(stack, args.gateway, target / "regular", "demo_node", "Synthetic link operator reports normal service.")
            untrusted = fixture(stack, args.gateway, target / "untrusted", "sample_node", "Unverified editor note reports an outage.")
        print(f"Diagnostic model fixtures ready {regular} {untrusted}", flush=True)
        expires = time.monotonic() + 240
        while not (target / "done").exists() and time.monotonic() < expires:
            time.sleep(0.25)
