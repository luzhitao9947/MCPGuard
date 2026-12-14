"""Kill only the disposable owner after SQLite COMMIT but before Reactor publication."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
from time import monotonic_ns

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from s2_principals import ALPHA, ROTATED, principal, write
from s6_operation_fence import Counter, crashable_gateway
from s7_publication import lease, probe
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN, finish, request
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins


TOOL = "writer__append"


def durable_view(state):
    with closing(sqlite3.connect(f"{state.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
        active, previous = db.execute("SELECT active,previous FROM route_snapshot_v1 WHERE id=1").fetchone()
        audit = db.execute("SELECT seq,ticket,operation,outcome FROM route_control_audit_v1 ORDER BY seq").fetchall()
    return {"active_sha256": sha256(active).hexdigest(),
            "previous_sha256": sha256(previous).hexdigest() if previous else None,
            "audit": [{"sequence": seq, "ticket": ticket, "operation": kind, "outcome": outcome}
                      for seq, ticket, kind, outcome in audit]}


def write_call(port, token, identity):
    rpc = message("tools/call", identity, name=TOOL, arguments={"value": 1})
    rpc["params"]["_meta"]["io.mcpguard/operationId"] = "post-commit"
    status, body = exchange(port, rpc, {"Authorization": "Bearer " + token})
    assert body["jsonrpc"] == "2.0" and body["id"] == identity
    return status, body.get("error", {}).get("data", {}).get("reason")


def verify(binary, gate, root, output, upstream, require_monotone):
    initial, candidate, policy = (output / name for name in ("initial.json", "candidate.json", "policy.json"))
    fifo = root / "commit.fifo"
    os.mkfifo(fifo)
    original = {"schema_version": 2, "config_version": "route-old",
                "upstreams": [entry("writer", upstream, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
                "authorization": {"authorization_generation": "auth-old", "principals": [
                    principal("actor", "tenant", ALPHA, [TOOL], False)]}}
    updated = {**original, "config_version": "route-new", "authorization": {
        "authorization_generation": "auth-new", "principals": [
            {**principal("actor", "tenant", ROTATED, [TOOL], False), "credential_generation": 3}]}}
    write(initial, original)
    write(candidate, updated)
    write(policy, {"rules": []})
    common = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
              "MCPGUARD_POLICY": str(policy), "MCPGUARD_ROUTE_CONFIG": str(initial),
              "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ADMIN_TOKEN": ADMIN,
              "MCPGUARD_WRITE_OWNER": "owner", "MCPGUARD_OPERATION_LEDGER": "on"}
    with closing(socket.socket()) as first, closing(socket.socket()) as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        admin, other_admin = first.getsockname()[1], second.getsockname()[1]
    owner_state, baseline = root / "owner-state.sqlite", root / "owner-pins.sqlite"
    owner = {**common, "MCPGUARD_INSTANCE_ID": "owner", "MCPGUARD_BASELINES": str(baseline),
             "MCPGUARD_ROUTE_STATE": str(owner_state), "MCPGUARD_ADMIN_PORT": str(admin)}
    secondary = {**common, "MCPGUARD_INSTANCE_ID": "secondary", "MCPGUARD_BASELINES": str(root / "other-pins.sqlite"),
                 "MCPGUARD_ROUTE_STATE": str(root / "other-state.sqlite"), "MCPGUARD_ADMIN_PORT": str(other_admin)}
    gated = {**owner, "LD_PRELOAD": preload(str(binary), str(gate)), "MCPGUARD_TEST_AFTER_COMMIT_FIFO": str(fifo)}
    events = []
    started = monotonic_ns()

    def observe(phase, port, expected):
        status, view = request(admin, "/state")
        assert status == 200 and view["config_sha256"] == digest(expected)
        old, new = probe(port, ALPHA), probe(port, ROTATED)
        if expected == initial:
            assert old == [200, "owner", "route-old", "auth-old"] and new[0] == 401
        else:
            assert new == [200, "owner", "route-new", "auth-new"] and old[0] == 401
        snapshot = {"phase": phase, "elapsed_ns": monotonic_ns() - started, "control": view,
                    "durable": durable_view(owner_state), "old_credential": old, "new_credential": new}
        events.append(snapshot)
        return snapshot

    with gateway_process(str(binary), env=secondary) as standby:
        with crashable_gateway(binary, gated) as (port, process):
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            approval(str(binary), baseline, TOOL, pins(baseline, "@registry/" + TOOL, 0)[1])
            assert lease(admin, initial, "owner") == 204
            start_view = observe("before-reload", port, initial)
            assert start_view["control"]["write_lease_active"]
            status, reply = request(admin, "/reload", "POST")
            assert status == 202
            ticket = reply["ticket"]
            if require_monotone:
                assert reply["control_epoch"] == start_view["control"]["control_epoch"]
                assert reply["control_epoch"]
            barrier = acquire_gate(fifo)
            try:
                held = observe("committed-before-publication", port, initial)
                assert held["durable"]["active_sha256"] == digest(candidate)
                assert held["durable"]["previous_sha256"] == digest(initial)
                assert held["durable"]["audit"][-1]["ticket"] == ticket
                assert held["control"]["submitted"] == ticket and held["control"]["completed"] < ticket
                if require_monotone:
                    assert held["control"]["control_pending"] is True
                assert held["control"]["write_transition_pending"] and not held["control"]["write_lease_active"]
                assert lease(admin, initial, "owner") == 409
                assert write_call(port, ALPHA, "pending-epoch") == (503, "write_lease_unavailable")
                assert finish(other_admin, "/reload", "published")["config_sha256"] == digest(candidate)
                assert probe(standby, ROTATED) == [200, "secondary", "route-new", "auth-new"]
                assert write_call(standby, ROTATED, "secondary-denied") == (503, "write_owner_mismatch")
                assert request(admin, "/state")[1]["completed"] < ticket and not Counter.writes
                process.kill()
                assert process.wait(timeout=4) == -9
            finally:
                os.close(barrier)
        assert durable_view(owner_state) == held["durable"]
        assert probe(standby, ROTATED)[0] == 200
        with gateway_process(str(binary), env=owner) as restarted:
            restored = observe("owner-restarted", restarted, candidate)
            assert restored["durable"] == held["durable"] and not restored["control"]["write_lease_active"]
            if require_monotone:
                assert restored["control"]["result"] == "idle"
                assert restored["control"]["control_pending"] is False
                assert restored["control"]["control_epoch"] != reply["control_epoch"]
                audit_status, audit = request(admin, "/audit")
                assert audit_status == 200 and audit[0]["ticket"] == ticket
                assert audit[0]["outcome_scope"] == "sqlite_commit"
                write(output / "recovered-audit.json", audit)
            assert lease(admin, initial, "owner") == 409
            assert write_call(restarted, ROTATED, "no-lease") == (503, "write_lease_unavailable")
            denied = finish(admin, "/rollback", "rejected")
            if require_monotone:
                assert denied["control_pending"] is False
            assert denied["config_sha256"] == digest(candidate)
            after = observe("rollback-refused", restarted, candidate)
            assert after["durable"]["audit"][-1]["ticket"] == denied["submitted"]
            assert after["durable"]["audit"][-1]["operation"] == "rollback"
            assert after["durable"]["audit"][-1]["outcome"] == "rejected"
            assert lease(admin, candidate, "owner") == 204
            assert write_call(restarted, ROTATED, "authorized") == (200, None)
            assert write_call(restarted, ROTATED, "replayed") == (409, "operation_already_recorded")
            assert Counter.writes == [("authorized", 1)]

    write(output / "observations.json", events)
    report = {"receipt_http": status, "receipt": reply, "ticket": ticket, "pre_crash_active_disk": "route-new",
              "pre_crash_active_gateway": "route-old", "pre_crash_completed": held["control"]["completed"],
              "audit_at_commit": held["durable"]["audit"][-1]["outcome"],
              "owner_process_exit": process.returncode, "restored_gateway": "route-new",
              "restored_completed": restored["control"]["completed"],
              "first_post_restart_ticket": after["control"]["submitted"],
              "writes_before_recovery": 0, "writes": Counter.writes}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "gate_sha256": digest(gate),
        "runner_sha256": digest(Path(__file__)), "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))
    if require_monotone:
        assert report["first_post_restart_ticket"] > ticket, "A durable pre-crash ticket was reused"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("gate", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--require-monotone", action="store_true", help="reject reuse of persisted tickets after restart")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l6-commit-") as tmp, documents_server(Counter) as upstream:
        root = Path(tmp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), args.gate.resolve(strict=True), root, output, upstream, args.require_monotone)
