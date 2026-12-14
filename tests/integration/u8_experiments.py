"""Exercise authenticated job control and real isolated subprocesses."""
import argparse
from contextlib import closing, contextmanager
import csv
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, request
from u3_registry import TOKEN
from u3_registry_live import write
from u3_snapshot import HeldCatalog, rpc
from u8_roles_audit import READER


def until(predicate, limit=25):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for job state")


@contextmanager
def fixture(binary, root, assets, *, course=False):
    with closing(socket.socket()) as port:
        port.bind(("127.0.0.1", 0))
        admin = port.getsockname()[1]
    directory = root / ("jobs" if course else "runs")
    directory.mkdir(mode=0o700)
    startup = root / "routes.json"
    with documents_server(HeldCatalog) as upstream:
        write(startup, upstream, "A", "C1", ["search", "summary"])
        env = {**env_for("", "off"), "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
               "MCPGUARD_ADMIN_READ_TOKEN": READER, "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_EXPERIMENT_ROOT": str(directory), "MCPGUARD_EXPERIMENT_BASELINE": "/usr/bin/false",
               "MCPGUARD_ROUTE_CONFIG": str(startup), "MCPGUARD_ROUTE_RELOAD": str(startup),
               "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite")}
        if assets:
            env["MCPGUARD_ADMIN_WEB_ROOT"] = str(assets)
        if course:
            env["MCPGUARD_COURSE_DEMO"] = "on"
        with gateway_process(binary, env=env) as data:
            yield admin, data, directory


def post(admin, path, payload=None, token=ADMIN, origin=None):
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    with closing(HTTPConnection("127.0.0.1", admin, timeout=3)) as client:
        client.request("POST", path, json.dumps(payload) if payload is not None else None, headers)
        response = client.getresponse()
        data = response.read()
        return response.status, json.loads(data) if response.getheader("Content-Type") == "application/json" else None


def start(admin, payload):
    def attempt():
        status, reply = post(admin, "/experiments/run", payload)
        assert status in (202, 409), (status, reply)
        return reply
    return until(attempt)["job_id"]


def job(admin, identifier, *states):
    status, reply = request(admin, f"/experiments/jobs/{identifier}", token=READER)
    return reply if status == 200 and reply["state"] in states else None


def live_group(directory, group=None):
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                continue
            pgrp = int(fields[2])
            match = pgrp == group if group is not None else str(directory).encode() in (proc / "cmdline").read_bytes()
            if match:
                return pgrp
        except (OSError, IndexError, ValueError):
            continue
    return None


def scenario(admin, data, directory, has_web):
    previous = directory / "historical.csv"
    previous.write_bytes(b"retained baseline\n")
    assert request(admin, "/experiments", token=None)[0] == 401
    status, specs = request(admin, "/experiments", token=READER)
    assert status == 200 and {item["experiment_id"] for item in specs} == {
        "workflow", "diagnosis", "stream", "security", "resilience", "performance", "operations"}
    assert post(admin, "/experiments/run", {"experiment_id": "course", "step": 1})[0] == 400
    run_path = "/experiments/run"
    allowed = {"experiment_id": "workflow"}
    assert post(admin, run_path, allowed, READER)[0] == 403
    if has_web:
        assert post(admin, run_path, allowed, origin="http://invalid.local")[0] == 403
    for invalid in ({"experiment_id": "unregistered"}, {**allowed, "node": "outside"},
                    {"experiment_id": "stream", "per_case": "1"}, {"experiment_id": "stream", "per_case": 5},
                    {"experiment_id": "stream", "per_case": True}, {"experiment_id": "security"}):
        assert post(admin, run_path, invalid)[0] == 400, invalid

    run = start(admin, allowed)
    completed = until(lambda: job(admin, run, "SUCCEEDED", "FAILED"))
    assert completed["state"] == "SUCCEEDED", completed
    status, payload = request(admin, f"/experiments/jobs/{run}/results", token=READER)
    assert status == 200 and payload["job_id"] == run
    workflow = json.loads(payload["files"]["workflow.json"])
    graph = json.loads(payload["files"]["trace.json"])
    assert workflow["outcome"] == "complete"
    assert all(step["attempts"][0]["status"] == 200 for step in workflow["steps"].values())
    assert {"mcp.agent.workflow", "mcp.gateway.receive", "mcp.upstream.request"} <= {item["event"] for item in graph["nodes"]}
    assert rpc(data, "tools/call", "after-workflow", TOKEN)[0] == 200

    running = start(admin, {"experiment_id": "stream", "per_case": 4})
    state = until(lambda: job(admin, running, "RUNNING"))
    group = until(lambda: live_group(directory / state["result_directory"]))
    cancel = f"/experiments/jobs/{running}/cancel"
    assert post(admin, cancel, token=READER)[0] == 403
    assert rpc(data, "tools/call", "during-stream", TOKEN)[0] == 200
    until(lambda: post(admin, cancel)[0] == 202)
    until(lambda: job(admin, running, "CANCELLED"))
    until(lambda: live_group(directory, group) is None)

    failure = start(admin, {"experiment_id": "performance", "count": 4})
    failed = until(lambda: job(admin, failure, "FAILED"))
    assert failed["exit_code"] != 0 and failed["stderr"], failed
    assert rpc(data, "tools/call", "after-failure", TOKEN)[0] == 200
    audit = request(admin, "/audit", token=READER)[1]
    assert sum(row["operation"] == "experiment_run" and row["outcome"] == "published" for row in audit) == 3
    assert any(row["operation"] == "experiment_cancel" and row["outcome"] == "published" for row in audit)
    assert previous.read_bytes() == b"retained baseline\n"


def timeout_scenario(admin, data, directory):
    active = start(admin, {"experiment_id": "stream", "per_case": 4})
    state = until(lambda: job(admin, active, "RUNNING"))
    group = until(lambda: live_group(directory / state["result_directory"]))
    assert group != os.getpgrp()
    os.killpg(group, signal.SIGSTOP)
    queued = start(admin, {"experiment_id": "workflow"})
    until(lambda: job(admin, queued, "QUEUED"))
    rejected = start(admin, {"experiment_id": "workflow"})
    until(lambda: any(item["ticket"] == rejected and item["outcome"] == "rejected"
                      for item in request(admin, "/audit", token=READER)[1]))
    until(lambda: post(admin, f"/experiments/jobs/{queued}/cancel")[0] == 202)
    assert until(lambda: job(admin, queued, "CANCELLED"))["result_directory"] is None
    probes = 0
    limit = time.monotonic() + 100
    while time.monotonic() < limit:
        probes += 1
        assert rpc(data, "tools/call", f"during-timeout-{probes}", TOKEN)[0] == 200
        terminal = job(admin, active, "TIMED_OUT", "FAILED", "SUCCEEDED")
        if terminal:
            assert terminal["state"] == "TIMED_OUT", terminal
            until(lambda: live_group(directory, group) is None)
            print(f"Confirmed timeout, queued cancellation, finite capacity and {probes} data-plane probes")
            return
        time.sleep(2)
    raise AssertionError("Fixed stream job deadline did not expire")


def stream_result(admin):
    identifier = start(admin, {"experiment_id": "stream", "per_case": 1})
    completed = until(lambda: job(admin, identifier, "SUCCEEDED", "FAILED"))
    assert completed["state"] == "SUCCEEDED", completed
    status, result = request(admin, f"/experiments/jobs/{identifier}/results", token=READER)
    assert status == 200
    files = result["files"]
    summary = json.loads(files["summary.json"])
    rows = list(csv.DictReader(files["streaming_security.csv"].splitlines()))
    assert len(rows) == 27 and {row["mode"] for row in rows} == set(summary), (len(rows), summary)
    assert all(item["normal_attempted"] == item["normal_completed"] == 3 for item in summary.values())
    print("Completed real stream job and retrieved matching CSV and chart summary")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--timeout-check", action="store_true")
    parser.add_argument("--stream-result-check", action="store_true")
    args = parser.parse_args()
    assets = args.assets.resolve(strict=True) if args.assets else None
    with tempfile.TemporaryDirectory() as temporary, fixture(args.gateway, Path(temporary), assets) as (admin, data, runs):
        if args.serve:
            print(f"Experiment UI http://127.0.0.1:{admin}/", flush=True)
            time.sleep(180)
        elif args.timeout_check:
            timeout_scenario(admin, data, runs)
        elif args.stream_result_check:
            stream_result(admin)
        else:
            scenario(admin, data, runs, assets is not None)
            print("Authenticated jobs, workflow Trace, cancellation, failed baseline, data-plane continuity passed")
