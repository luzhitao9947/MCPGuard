"""Hold an actual approval observation across an authorization publication."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, ROTATED, principal, write
from s4_tenant_budget import Peer
from tools.v2_stream_experiment import digest, tree_hash
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


def verify(binary, gate, output):
    startup, candidate, policy = output / "startup.json", output / "candidate.json", output / "policy.json"
    write(policy, {"rules": []})
    with tempfile.TemporaryDirectory(prefix="s5-approval-gate-") as tmp, documents_server(Peer) as peer:
        root = Path(tmp)
        baseline, state, fifo = root / "pins.sqlite", root / "route-state.sqlite", root / "worker.fifo"
        tool = "docs__search"
        initial = {"schema_version": 2, "config_version": "before", "upstreams": [entry("docs", peer)],
                   "authorization": {"authorization_generation": "before",
                                      "principals": [principal("caller", "tenant", ALPHA, [tool], False)]}}
        after = {"authorization_generation": "after", "principals": [
            {**principal("caller", "tenant", ROTATED, [tool], False), "credential_generation": 3}]}
        write(startup, initial)
        write(candidate, {**initial, "config_version": "after", "authorization": after})
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(startup), "MCPGUARD_ROUTE_RELOAD": str(candidate),
               "MCPGUARD_ROUTE_STATE": str(state), "MCPGUARD_BASELINES": str(baseline),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_METRICS": "on", "MCPGUARD_DEADLINE_MS": "3000"}
        with gateway_process(str(binary), env=env) as port:
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])
        os.mkfifo(fifo)
        env = {**env, "LD_PRELOAD": preload(str(binary), str(gate)),
               "MCPGUARD_TEST_SQLITE_GATE": str(fifo)}
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(1) as pool:
            def call(token, identity):
                return exchange(port, message("tools/call", identity, name=tool, arguments={"query": "闸门"}),
                                {"Authorization": "Bearer " + token})

            pending = pool.submit(call, ALPHA, "pending-approval")
            fd = acquire_gate(fifo)
            try:
                assert metrics(port)["mcpguard_pin_worker_pending"] == 1
                change(port, pid, signal.SIGHUP, "published")
                status, reply = pending.result(timeout=3)
                assert status == 403 and reply["error"]["data"]["reason"] == "principal_authorization_revoked"
                assert Peer.work == []
                assert metrics(port)["mcpguard_pin_worker_pending"] == 1
            finally:
                os.close(fd)
            wait(lambda: metrics(port)["mcpguard_pin_worker_completed_total"] == 1)
            assert Peer.work == []
            assert call(ROTATED, "new-credential")[0] == 200
            assert Peer.work == ["new-credential"]
            write(output / "metrics.json", metrics(port))
    report = {"gateway_sha256": digest(binary), "publication_before_approval_release": True,
              "old_request_http": 403, "late_approval_business_dispatches": 0, "new_request_http": 200}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "gate_sha256": digest(gate),
        "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("gate", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s5-approval-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), args.gate.resolve(strict=True), output)
