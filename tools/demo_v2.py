"""Run the local no-key MCPGuard course demo and write isolated evidence."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import time

from tools.trace_report import propagation_graph, read_rows

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import request
from u3_multitool import approval
from u3_registry import entry, pins
from u7_diagnosis_workflow import running
from u8_experiments import post, until
from agents.deterministic import exchange, message
from agents.diagnosis_workflow import workflow
from servers.catalog_fixture import CatalogFixture
from servers.network_diagnostics import DiagnosticServer, MeasurementHandler


def record(path, body):
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def catalog_call(port, token):
    return exchange(port, message("tools/call", "course-fault", name="catalog__inspect", arguments={"label": "demo"}),
                    {"Authorization": "Bearer " + token})


def control(admin, token, path, body=None):
    def submit():
        status, receipt = post(admin, path, body, token)
        assert status in (202, 409), (path, status)
        return receipt
    ticket = until(submit)["ticket"]
    until(lambda: request(admin, "/state", token=token)[1]["completed"] == ticket)
    assert request(admin, "/state", token=token)[1]["result"] == "published", path


def verify(admin, data, token, admin_token, variant, database):
    baseline, _ = catalog_call(data, token)
    variant.write_text("schema\n", encoding="ascii")
    quarantined, _ = catalog_call(data, token)
    current = pins(database, "@registry/catalog__inspect", 0)[1]
    control(admin, admin_token, "/approve", {"tool": "catalog__inspect", "digest": current})
    approved, _ = catalog_call(data, token)
    control(admin, admin_token, "/reload")
    fault, _ = catalog_call(data, token)
    control(admin, admin_token, "/faults/stop")
    restored, _ = catalog_call(data, token)
    states = [baseline, quarantined, approved, fault, restored]
    assert states == [200, 403, 200, 503, 200], states

    def submit_workflow():
        status, receipt = post(admin, "/experiments/run", {"experiment_id": "workflow"}, admin_token)
        assert status in (202, 409), status
        return receipt
    job_id = until(submit_workflow)["job_id"]
    def completed():
        status, job = request(admin, f"/experiments/jobs/{job_id}", token=admin_token)
        return job if status == 200 and job["finished_at"] else None
    job = until(completed)
    assert job["state"] == "SUCCEEDED", job
    status, payload = request(admin, f"/experiments/jobs/{job_id}/results", token=admin_token)
    graph = json.loads(payload["files"]["trace.json"])
    assert status == 200 and len(graph["nodes"]) > 0
    return {"catalog_http_sequence": states, "job_id": job_id, "job_state": job["state"], "trace_spans": len(graph["nodes"])}


def demo(binary, assets, root, *, check=False, otlp_port=None):
    token, admin_token, reader_token = (secrets.token_hex(32) for _ in range(3))
    initial, next_config, variant, log, approvals, policy = (root / name for name in
        ("initial.json", "candidate.json", "catalog.txt", "logs.json", "pins.sqlite", "policy.json"))
    variant.write_text("stable\n", encoding="ascii")
    record(log, [{"node": "demo_node", "severity": "info", "message": "Synthetic local diagnostic sample"}])
    record(policy, {"rules": []})
    jobs = root / "jobs"
    jobs.mkdir(mode=0o700)
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    with ExitStack() as stack:
        target = stack.enter_context(documents_server(MeasurementHandler))
        logs = stack.enter_context(running(DiagnosticServer(0, "logs", "demo_node", log=log)))
        metrics = stack.enter_context(running(DiagnosticServer(0, "metrics", "demo_node", token=token)))
        diagnostic = stack.enter_context(running(DiagnosticServer(0, "active", "demo_node", target=target)))
        catalog = ThreadingHTTPServer(("127.0.0.1", 0), CatalogFixture)
        catalog.variant_file = variant
        stack.enter_context(running(catalog))
        bindings = [entry("logs", logs.server_port, "read"), entry("metrics", metrics.server_port, "sample"),
                    entry("diagnostics", diagnostic.server_port, "probe"), entry("catalog", catalog.server_port, "inspect")]
        config = {"schema_version": 2, "config_version": "normal", "fault_rule_version": "off",
                  "faults": {"rules": []}, "upstreams": bindings}
        record(initial, config)
        record(next_config, {**config, "config_version": "fault", "fault_rule_version": "pre-request", "faults": {"rules": [
            {"id": "course-fault", "tool": "catalog__inspect", "requestId": "course-fault", "direction": "request",
             "injectionPoint": "pre_request", "action": "http", "value": 503}]}})
        env = {**env_for("", "on"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": token,
               "MCPGUARD_ROUTE_CONFIG": str(initial), "MCPGUARD_ROUTE_RELOAD": str(next_config),
               "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite"), "MCPGUARD_BASELINES": str(approvals),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": admin_token,
               "MCPGUARD_ADMIN_READ_TOKEN": reader_token, "MCPGUARD_ADMIN_WEB_ROOT": str(assets),
               "MCPGUARD_EXPERIMENT_ROOT": str(jobs), "MCPGUARD_TRACE_LOG": str(root / "gateway.jsonl"), "MCPGUARD_METRICS": "on"}
        env.pop("MCPGUARD_FAULT_CONFIG")
        if otlp_port:
            env["MCPGUARD_OTLP_PORT"] = str(otlp_port)
        data = stack.enter_context(gateway_process(str(binary), env=env))
        metrics.target = data
        assert exchange(data, message("tools/list", "demo-enroll"), {"Authorization": "Bearer " + token})[0] == 200
        for binding in bindings:
            name = f"{binding['id']}__{binding['tool']}"
            approval(str(binary), approvals, name, pins(approvals, "@registry/" + name, 0)[1])
        result = workflow(data, "demo_node", token=token, task_id="course-demo")
        assert result["outcome"] == "complete", result
        record(root / "workflow.json", result)
        if check:
            report = verify(admin, data, token, admin_token, variant, approvals)
            record(root / "report.json", report)
            print(json.dumps(report), flush=True)
        else:
            record(root / "session.json", {"data_port": data, "token": token})
            print(f"Console http://127.0.0.1:{admin}/\nAdministrator {admin_token}\nReader {reader_token}\nRun directory {root}", flush=True)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    record(root / "trace.json", propagation_graph(read_rows([root / "gateway.jsonl"])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path)
    parser.add_argument("--assets", type=Path, default=ROOT / "web-admin/dist")
    parser.add_argument("--probe", type=Path, help="Run the fixed catalog probe using a local demo directory")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--otlp-port", type=int)
    args = parser.parse_args()
    if args.probe:
        data = json.loads((args.probe / "session.json").read_text(encoding="utf-8"))
        status, body = catalog_call(data["data_port"], data["token"])
        print(json.dumps({"status": status, "body": body}, ensure_ascii=False, indent=2))
    else:
        if not args.gateway or (args.otlp_port is not None and not 1 <= args.otlp_port <= 65535):
            parser.error("--gateway and a valid optional loopback --otlp-port are required")
        base = Path.home() / ".cache" / "mcpguard" / "demo"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        location = Path(tempfile.mkdtemp(prefix="run-", dir=base))
        print(f"Demo evidence {location}", flush=True)
        demo(args.gateway.resolve(strict=True), args.assets.resolve(strict=True), location, check=args.check, otlp_port=args.otlp_port)
