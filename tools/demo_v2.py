"""Run the local no-key MCPGuard course demo and write isolated evidence."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import time

from tools.trace_report import propagation_graph, read_rows
from tools.course_probe import catalog_call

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


def control(admin, token, epoch, path, body=None):
    def submit():
        status, receipt = post(admin, path, body, token)
        assert status in (202, 409), (path, status)
        return receipt if status == 202 else None
    receipt = until(submit)
    assert receipt["control_epoch"] == epoch
    def applied():
        code, state = request(admin, "/state", token=token)
        assert code == 200 and state["control_epoch"] == epoch and state["completed"] <= receipt["ticket"]
        if state["completed"] == receipt["ticket"]:
            assert state["result"] == "published", state
            return state
    return receipt, until(applied)


def verify(admin, token, reader, epoch):
    assert post(admin, "/experiments/run", {"experiment_id": "course", "step": 2}, reader)[0] == 403
    for bad in ({"step": 0}, {"step": 6}, {"step": "2"}, {"step": 1, "tool": "other"}):
        assert post(admin, "/experiments/run", {"experiment_id": "course", **bad}, token)[0] == 400
    def run(step):
        spec = {"experiment_id": "course", "step": step} if step else {"experiment_id": "workflow"}
        receipt, _ = control(admin, token, epoch, "/experiments/run", spec)
        job_id = receipt["job_id"]
        def completed():
            status, job = request(admin, f"/experiments/jobs/{job_id}", token=reader)
            return job if status == 200 and job["finished_at"] else None
        job = until(completed)
        assert job["state"] == "SUCCEEDED" and job["experiment_id"] == spec["experiment_id"], job
        status, payload = request(admin, f"/experiments/jobs/{job_id}/results", token=reader)
        assert status == 200 and payload["job_id"] == job_id
        graph = json.loads(payload["files"]["trace.json"])
        assert graph["nodes"] and graph["edges"]
        report = json.loads(payload["files"]["report.json" if step else "workflow.json"])
        if step:
            assert report["step"] == job["step"] == step and report["control_epoch"] == epoch
            assert report["request_id"] == report["reply"]["id"] == "course-fault"
            assert {n["id"][0] for n in graph["nodes"]} == {report["trace_id"]}
        return job_id, report, len(graph["nodes"])

    job, workflow_result, count = run(0)
    assert workflow_result["tcp_status"] == "connected" and workflow_result["outcome"] == "complete"
    assert all(workflow_result["steps"][k]["attempts"][-1]["status"] == 200 for k in ("logs","metrics","active"))
    calls, tickets = [], []
    for step in range(1, 6):
        if step >= 3:
            path = ("/approve", "/reload", "/faults/stop")[step-3]
            payload = {"tool": "catalog__inspect", "digest": calls[1]["pending"]} if step == 3 else None
            assert post(admin, path, payload, reader)[0] == 403
            receipt, state = control(admin, token, epoch, path, payload)
            tickets.append(receipt["ticket"])
            if step >= 4:
                assert state["config_version"] == "fault" and state["faults_stopped"] == (step == 5)
        job_id, row, _ = run(step)
        print("course", step, row["status"], flush=True)
        assert row["status"] == [200,403,200,503,200][step-1], row
        assert row["definition"]["inputSchema"]["properties"]["label"]["maxLength"] == (32 if step == 1 else 8)
        if step == 2:
            assert row["approved"] == calls[0]["approved"] and row["pending"] and row["pending"] != row["approved"]
            assert row["reply"]["error"]["data"]["reason"] == "definition_quarantined"
            assert any(s["attributes"].get("mcp.security.reason") == "definition_quarantined" for s in row["spans"]), row
        elif step == 4:
            assert row["reply"]["error"]["code"] == -32603
            assert any(s["event"] == "mcp.fault.evaluate" and s["attributes"].get("fault.injected")
                       and s["attributes"]["fault.rule_id"] == "course-fault"
                       and s["attributes"]["fault.injection_point"] == "pre_request"
                       and s["attributes"]["fault.value"] == 503 and s["attributes"]["fault.outcome"] == "applied"
                       for s in row["spans"]), row
        else:
            assert not row["pending"] and row["approved"]
            assert "error" not in row["reply"] and not row["reply"]["result"].get("isError")
            assert row["reply"]["result"]["resultType"] == "complete"
            assert row["reply"]["result"]["structuredContent"] == {
                "provenance":"synthetic_fixture", "variant":"stable" if step == 1 else "schema"}
            if step >= 3:
                assert row["approved"] == calls[1]["pending"]
        calls.append({k: row[k] for k in ("status", "trace_id", "approved", "pending")} | {"job": job_id})
    assert len({r["trace_id"] for r in calls}) == 5
    return {"catalog_http_sequence": [row["status"] for row in calls], "job_id": job,
            "job_state": "SUCCEEDED", "trace_spans": count, "control_epoch": epoch, "controls": tickets, "calls": calls}


def demo(binary, assets, root, *, check=False, otlp_port=None, wait_for_exit=None):
    # A cold WSL mount can take longer than the integration fixture's five seconds.
    os.environ.setdefault("MCPGUARD_TEST_STARTUP_SECONDS", "30")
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
               "MCPGUARD_EXPERIMENT_ROOT": str(jobs), "MCPGUARD_COURSE_DEMO": "on",
               "MCPGUARD_TRACE_LOG": str(root / "gateway.jsonl"), "MCPGUARD_METRICS": "on"}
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
        epoch = request(admin, "/state", token=reader_token)[1]["control_epoch"]
        session = root / "session.json"
        with os.fdopen(os.open(session, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump({"data_port": data, "token": token, "catalog_port": catalog.server_port, "control_epoch": epoch}, f)
        stack.callback(session.unlink, missing_ok=True)
        if check:
            report = verify(admin, admin_token, reader_token, epoch)
            record(root / "report.json", report)
            print(json.dumps(report), flush=True)
        else:
            print(f"Console http://127.0.0.1:{admin}/\nAdministrator {admin_token}\nReader {reader_token}\nRun directory {root}", flush=True)
            try:
                if wait_for_exit:
                    wait_for_exit()
                else:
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
