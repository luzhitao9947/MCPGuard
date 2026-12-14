"""Cross a real write lease deadline while durable admission is waiting in SQLite."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
from time import monotonic_ns

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, principal, write
from s6_operation_fence import Counter
from s7_publication import lease
from tools.v2_stream_experiment import digest, tree_hash
from u3_admin import ADMIN, request
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


def verify(binary, gate, root, output, peer):
    config, policy, audit = (output / name for name in ("routes.json", "policy.json", "gateway.jsonl"))
    baseline, fifo = root / "pins.sqlite", root / "permit.fifo"
    os.mkfifo(fifo)
    tool = "fixture__append"
    write(config, {"schema_version": 2, "config_version": "lease-expiry", "upstreams": [
        entry("fixture", peer, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
        "authorization": {"authorization_generation": "lease-auth", "principals": [
            principal("caller", "fixture", ALPHA, [tool], False)]}})
    write(policy, {"rules": []})
    with closing(socket.socket()) as reserved:
        reserved.bind(("127.0.0.1", 0))
        admin = reserved.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_ROUTE_CONFIG": str(config), "MCPGUARD_ROUTE_RELOAD": str(config),
           "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite"), "MCPGUARD_BASELINES": str(baseline),
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_METRICS": "on",
           "MCPGUARD_DEADLINE_MS": "5000", "MCPGUARD_INSTANCE_ID": "owner", "MCPGUARD_WRITE_OWNER": "owner",
           "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "LD_PRELOAD": preload(str(binary), str(gate)), "MCPGUARD_TEST_SQLITE_GATE": str(fifo),
           "MCPGUARD_TEST_LEDGER_GATE": "1"}
    auth = {"Authorization": "Bearer " + ALPHA}

    def call(port, operation, identity):
        rpc = message("tools/call", identity, name=tool, arguments={"value": 1})
        rpc["params"]["_meta"]["io.mcpguard/operationId"] = operation
        return exchange(port, rpc, auth)

    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as worker:
        assert exchange(port, message("tools/list", "enroll"), auth)[0] == 200
        approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])
        assert lease(admin, config, "owner") == 204
        start = monotonic_ns()
        response = worker.submit(call, port, "late-permit", "held")
        hold = acquire_gate(fifo)
        try:
            assert request(admin, "/state")[1]["write_lease_active"]
            assert metrics(port)["mcpguard_pin_worker_pending"] == 1
            wait(lambda: request(admin, "/state")[1]["write_lease_active"] is False, seconds=2)
            assert not response.done() and not Counter.writes
        finally:
            os.close(hold)
        status, body = response.result(timeout=3)
        elapsed_ns = monotonic_ns() - start
        assert status == 503 and body["error"]["data"]["reason"] == "write_lease_unavailable"
        wait(lambda: metrics(port)["mcpguard_pin_worker_pending"] == 0)
        with closing(sqlite3.connect(baseline)) as db:
            assert db.execute("SELECT state FROM operation_ledger_v1").fetchall() == [(5,)]
        assert not Counter.writes
        assert lease(admin, config, "owner") == 204
        assert call(port, "late-permit", "repeat")[0] == 409
        assert call(port, "fresh-permit", "fresh")[0] == 200
        assert Counter.writes == [("fresh", 1)]

    report = {"held_sqlite_operation_http": status, "client_elapsed_ns": elapsed_ns, "held_operation_state": 5,
              "held_operation_dispatches": 0, "repeated_operation_http": 409, "fresh_writes": Counter.writes}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "gate_sha256": digest(gate), "runner_sha256": digest(Path(__file__)),
        "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("gate", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="s11-late-permit-") as temp, documents_server(Counter) as peer:
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), args.gate.resolve(strict=True), root, output, peer)
