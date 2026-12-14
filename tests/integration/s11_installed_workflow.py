"""Check the installed gateway, its fixed job catalog and an actual local workflow."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from u3_admin import request
from u3_registry import TOKEN
from u3_snapshot import rpc
from u8_experiments import fixture, job, post, start, until
from u8_roles_audit import READER


def verify(binary, root):
    with fixture(str(binary), root, None) as (admin, data, _):
        status, catalog = request(admin, "/experiments", token=READER)
        assert status == 200
        assert {item["experiment_id"] for item in catalog if item["available"]} == {
            "workflow", "diagnosis", "stream", "resilience", "performance", "operations"}
        allowed = {"experiment_id": "workflow"}
        assert post(admin, "/experiments/run", allowed, READER)[0] == 403
        assert post(admin, "/experiments/run", {**allowed, "script": "other"})[0] == 400
        identifier = start(admin, allowed)
        terminal = until(lambda: job(admin, identifier, "SUCCEEDED", "FAILED"))
        assert terminal["state"] == "SUCCEEDED", terminal
        status, result = request(admin, f"/experiments/jobs/{identifier}/results", token=READER)
        assert status == 200 and result["job_id"] == identifier
        workflow = json.loads(result["files"]["workflow.json"])
        assert workflow["outcome"] == "complete"
        statuses = {name: step["attempts"][0]["status"] for name, step in workflow["steps"].items()}
        assert statuses == {"logs": 200, "metrics": 200, "active": 200}
        assert rpc(data, "tools/call", "independent-call", TOKEN)[0] == 200
    return {"binary_sha256": sha256(binary.read_bytes()).hexdigest(), "job_id": identifier,
            "terminal": terminal["state"], "workflow": statuses, "independent_tool_call": 200,
            "reader_submit": 403, "extra_script_field": 400}


def verify_runtime_only(binary, root):
    with documents_server() as peer, gateway_process(str(binary), peer) as port:
        code, result = exchange(port, message("tools/call", "only", name="documents__search", arguments={"query": "check"}))
        assert code == 200 and result["id"] == "only"
    try:
        with fixture(str(binary), root, None):
            raise AssertionError("Experiment service started without its installed helper")
    except RuntimeError as error:
        assert "Gateway exited with code 1" in str(error), error
    return {"data_plane_http": code, "missing_helper_startup_exit": 1}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--runtime-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mcpguard-installed-job-") as scratch:
        probe = verify_runtime_only if args.runtime_only else verify
        print(json.dumps(probe(args.gateway.resolve(strict=True), Path(scratch))))
