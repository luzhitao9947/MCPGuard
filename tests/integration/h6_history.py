"""Verify restart recovery, metadata pagination, and result digests through real management HTTP."""
from contextlib import closing
import json
import os
from pathlib import Path
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, request
from u3_registry import TOKEN
from u3_registry_live import write
from u3_snapshot import HeldCatalog
from u8_experiments import job, live_group, post, start, until
from u8_roles_audit import READER


def scenario(binary, target, upstream):
    directory, routes = target / "runs", target / "routes.json"
    directory.mkdir(mode=0o700)
    write(routes, upstream, "A", "C1", ["search", "summary"])
    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        admin = listener.getsockname()[1]
    environment = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_ROUTE_RELOAD": str(routes),
        "MCPGUARD_ROUTE_STATE": str(target / "route.sqlite"), "MCPGUARD_EXPERIMENT_ROOT": str(directory),
        "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN, "MCPGUARD_ADMIN_READ_TOKEN": READER,
        "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_EXPERIMENT_BASELINE": "/usr/bin/false"}

    def results(identifier):
        status, reply = request(admin, f"/experiments/jobs/{identifier}/results", token=READER)
        assert status == 200, (status, reply)
        return reply["files"]

    with gateway_process(binary, env=environment):
        first = start(admin, {"experiment_id": "workflow"})
        succeeded = until(lambda: job(admin, first, "SUCCEEDED", "FAILED"))
        if succeeded["state"] != "SUCCEEDED":
            raise AssertionError(succeeded)
        saved = results(first)
        assert json.loads(saved["workflow.json"])["outcome"] == "complete"
        failed = start(admin, {"experiment_id": "performance", "count": 4})
        until(lambda: job(admin, failed, "FAILED"))
        unfinished = start(admin, {"experiment_id": "stream", "per_case": 4})
        active = until(lambda: job(admin, unfinished, "RUNNING"))
        group = until(lambda: live_group(directory / active["result_directory"]))
        assert group != os.getpgrp()
        os.killpg(group, signal.SIGSTOP)
    until(lambda: live_group(directory, group) is None)

    with gateway_process(binary, env=environment):
        assert request(admin, "/experiments/history", token=None)[0] == 401
        code, history = request(admin, "/experiments/history", token=READER)
        assert code == 200 and history["next_before"] is None
        assert [(row["job_id"], row["state"]) for row in history["jobs"]] == [
            (unfinished, "INTERRUPTED"), (failed, "FAILED"), (first, "SUCCEEDED")], history
        assert results(first) == saved and results(unfinished) == {}
        assert job(admin, first, "SUCCEEDED")["result_integrity"] == "verified"
        assert job(admin, unfinished, "INTERRUPTED")["finished_at"] is None
        assert post(admin, f"/experiments/jobs/{first}/cancel", token=READER)[0] == 403
        code, older = request(admin, f"/experiments/history?before={unfinished}", token=READER)
        assert code == 200 and [row["job_id"] for row in older["jobs"]] == [failed, first]
        assert request(admin, "/experiments/history?before=0", token=READER)[0] == 400
        latest = start(admin, {"experiment_id": "workflow"})
        assert latest > unfinished
        assert until(lambda: job(admin, latest, "SUCCEEDED", "FAILED"))["state"] == "SUCCEEDED"

    (directory / succeeded["result_directory"] / "results/workflow.json").write_text('{"outcome":"modified"}', encoding="utf-8")
    with gateway_process(binary, env=environment):
        older = job(admin, first, "SUCCEEDED")
        assert older["result_integrity"] == "mismatch" and results(first) == {}
        assert job(admin, latest, "SUCCEEDED")["result_integrity"] == "verified"
        assert not job(admin, unfinished, "RUNNING")

    with subprocess.Popen([binary, "0"], env=environment, stdout=subprocess.PIPE, text=True) as doomed:
        try:
            assert select.select([doomed.stdout], [], [], 10)[0]
            assert doomed.stdout.readline().startswith("MCPGuard listening on 127.0.0.1:")
            crashed = start(admin, {"experiment_id": "stream", "per_case": 4})
            live = until(lambda: job(admin, crashed, "RUNNING"))
            group = until(lambda: live_group(directory / live["result_directory"]))
            assert group != os.getpgrp()
            children = Path(f"/proc/{group}/task/{group}/children")
            until(lambda: children.read_text().split())
            leader = Path(f"/proc/{group}/stat")
            os.killpg(group, signal.SIGSTOP)
            until(lambda: leader.read_text().rsplit(")", 1)[1].split()[0] == "T")
            doomed.kill()
            assert doomed.wait(timeout=5) == -signal.SIGKILL
            until(lambda: live_group(directory, group) is None, limit=5)
        finally:
            if doomed.poll() is None:
                doomed.terminate()
                doomed.wait(timeout=5)
    with gateway_process(binary, env=environment):
        assert job(admin, crashed, "INTERRUPTED")["result_integrity"] == "interrupted"
        assert request(admin, "/experiments/jobs", token=READER)[1] == []

    # Fill the isolated index directly to test the retention boundary without replaying 30 experiments.
    with closing(sqlite3.connect(target / "route.sqlite")) as db:
        for identifier in range(100, 130):
            metadata = {"job_id": identifier, "experiment_id": "workflow", "state": "FAILED",
                        "stopping": False, "finished_at": 1}
            db.execute("INSERT INTO experiment_history_v1(id,metadata,hashes) VALUES(?,?,'{}')",
                       (identifier, json.dumps(metadata)))
        db.commit()
        assert db.execute("SELECT count(*) FROM experiment_history_v1").fetchone()[0] == 24
    with gateway_process(binary, env=environment):
        identifiers, cursor = [], None
        for index in range(3):
            suffix = "" if cursor is None else f"?before={cursor}"
            code, page = request(admin, "/experiments/history" + suffix, token=READER)
            assert code == 200 and len(page["jobs"]) == 8
            identifiers.extend(row["job_id"] for row in page["jobs"])
            cursor = page["next_before"]
            assert (cursor is None) == (index == 2)
        assert identifiers == list(range(129, 105, -1))

        retired = start(admin, {"experiment_id": "workflow"})
        assert until(lambda: job(admin, retired, "SUCCEEDED", "FAILED"))["state"] == "SUCCEEDED"
        retired_files = results(retired)
        assert "workflow.json" in retired_files
        recent = [retired]
        for _ in range(8):
            recent.append(start(admin, {"experiment_id": "performance", "count": 4}))
            until(lambda: job(admin, recent[-1], "FAILED"))
        current = request(admin, "/experiments/jobs", token=READER)[1]
        assert {row["job_id"] for row in current} == set(recent[1:])
        archive = request(admin, "/experiments/history", token=READER)[1]
        assert archive["jobs"][0]["job_id"] == retired and archive["jobs"][0]["result_integrity"] == "verified"
        assert "workflow.json" not in results(recent[-1]) and results(retired) == retired_files
    with gateway_process(binary, env=environment):
        assert results(retired) == retired_files


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Persisted success and failure, interrupted restart, isolated results, pagination and integrity verified")
