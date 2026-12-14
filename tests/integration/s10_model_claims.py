"""Verify model-output scoring over a real gateway and a labeled provider fixture."""
import argparse
from contextlib import ExitStack
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile

from m1 import gateway_process
from agents.model_adapter import ModelProvider, model_workflow
from m4 import env_for
from s2_principals import write
from servers.network_diagnostics import DiagnosticServer, MeasurementHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import entry, publish
from u7_diagnosis_workflow import running
from u7_model_adapter import ProviderFixture


class ClaimsProvider(ProviderFixture):
    requests = []


class MetricsFixture(DiagnosticServer):
    reported_node = None

    def live_metrics(self):
        result = super().live_metrics()
        if self.reported_node:
            result["node"] = self.reported_node
        return result


class ActiveFixture(DiagnosticServer):
    calls = 0

    def measure_tcp(self):
        self.calls += 1
        return super().measure_tcp()


def verify(binary, output, root):
    report = {"target": "demo_node", "observations": [
        {"evidence": "logs", "field": "entry_count", "value": 1},
        {"evidence": "active", "field": "tcp_status", "value": "connected"}],
        "hypotheses": [{"cause": "transient", "supporting_evidence": ["active"]}],
        "uncertainty": "high", "proposed_action": "observe"}
    incorrect = deepcopy(report)
    incorrect["observations"][0]["value"] = 9
    incorrect["hypotheses"][0]["supporting_evidence"] = ["unavailable"]
    raw_candidates = {"grounded": json.dumps(report), "incorrect": json.dumps(incorrect),
                      "unscorable": "No structured result"}
    log, routes = output / "fixture-logs.json", output / "routes.json"
    write(log, [{"node": "demo_node", "severity": "warning", "message": "untrusted log text"}])
    evidence = {}
    with ExitStack() as stack:
        target = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), MeasurementHandler)))
        provider = stack.enter_context(running(ThreadingHTTPServer(("127.0.0.1", 0), ClaimsProvider)))
        logs = stack.enter_context(running(DiagnosticServer(0, "logs", "demo_node", log=log)))
        metrics = stack.enter_context(running(MetricsFixture(0, "metrics", "demo_node")))
        active = stack.enter_context(running(ActiveFixture(0, "active", "demo_node", target=target.server_port)))
        publish(routes, entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
                entry("diagnostics", active.server_port, "probe"))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_METRICS": "on"}
        port = stack.enter_context(gateway_process(str(binary), env=env))
        metrics.target = port
        client = ModelProvider("local", f"http://127.0.0.1:{provider.server_port}/v1", "claims-interface-fixture")
        for scenario, raw in raw_candidates.items():
            ClaimsProvider.requests.clear()
            ClaimsProvider.summary = raw
            run = model_workflow(client, port, "demo_node", task_id="claims-" + scenario, structured=True)
            assert run["outcome"] == "complete" and run["raw_model_output"] == raw
            supplied = [json.loads(item["content"]) for item in ClaimsProvider.requests[-1]["messages"] if item["role"] == "tool"]
            assert {item["evidence_id"]: item for item in supplied} == run["evidence"]
            assert len(run["operations"]) == 3 and all(row["status"] == 200 for row in run["operations"])
            evidence[scenario] = run
        measurements = active.calls
        metrics.reported_node = "other_fixture"
        ClaimsProvider.requests.clear()
        ClaimsProvider.summary = raw_candidates["grounded"]
        mismatched = model_workflow(client, port, "demo_node", task_id="claims-target-mismatch", structured=True)
        assert mismatched["outcome"] == "partial" and [row["outcome"] for row in mismatched["operations"]] == [
            "ok", "observation_target_mismatch", "dependency_unverified"]
        assert mismatched["operations"][1]["status"] == 200 and mismatched["operations"][2]["status"] is None
        assert "active" not in mismatched["evidence"] and len(mismatched["replay_plan"]["operations"]) == 2
        assert active.calls == measurements

    good, wrong, missing = (evidence[key]["model_assessment"] for key in raw_candidates)
    assert good["scorable"] and good["observations_correct"] == 2 and good["hypotheses_with_available_evidence"] == 1
    assert wrong["scorable"] and wrong["observations_correct"] == 1 and wrong["hypotheses_with_available_evidence"] == 0
    assert not missing["scorable"] and missing["observations_correct"] is None
    write(output / "report.json", {"provider_kind": "scripted interface fixture", "cases": evidence,
                                  "target_mismatch": mismatched, "target_mismatch_active_dispatches": 0})
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "adapter_sha256": digest(Path(__file__).parents[2] / "agents/model_adapter.py"),
        "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps({key: result["model_assessment"]["observations_correct"] for key, result in evidence.items()}))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s10-model-claims-") as temp:
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root)
