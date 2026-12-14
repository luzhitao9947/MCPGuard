"""Revoke a request with a durable permit whose worker acknowledgement is still outstanding."""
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
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, ROTATED, principal, write
from s6_operation_fence import Counter
from s7_publication import lease, probe
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN, finish, request
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


TOOL = "writer__append"


def verify(binary, gate, native, output, peer):
    db, fifo = native / "pins.sqlite", native / "committed-permit.fifo"
    os.mkfifo(fifo)
    initial, candidate, policy, trace = (output / path for path in ("old.json", "rotated.json", "policy.json", "audit.jsonl"))
    write(policy, {"rules": []})
    for path, version, credential, generation in ((initial, "old", ALPHA, 2), (candidate, "new", ROTATED, 3)):
        actor = {**principal("caller", "tenant", credential, [TOOL], False), "credential_generation": generation}
        write(path, {"schema_version": 2, "config_version": version, "upstreams": [
            entry("writer", peer, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
            "authorization": {"authorization_generation": version, "principals": [actor]}})
    with closing(socket.socket()) as reserved:
        reserved.bind(("127.0.0.1", 0))
        admin = reserved.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_ROUTE_CONFIG": str(initial), "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_ROUTE_STATE": str(native / "state.sqlite"), "MCPGUARD_BASELINES": str(db),
           "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_INSTANCE_ID": "owner", "MCPGUARD_WRITE_OWNER": "owner",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_METRICS": "on",
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN, "MCPGUARD_DEADLINE_MS": "5000"}
    gated = {**env, "LD_PRELOAD": preload(str(binary), str(gate)), "MCPGUARD_TEST_COMMITTED_PERMIT": str(fifo)}
    trace_ids = {identity: uuid4().hex for identity in ("held", "new-request", "fresh", "after-restart")}
    events = []
    start = monotonic_ns()

    def call(port, token, identity, operation):
        rpc = message("tools/call", identity, name=TOOL, arguments={"value": 1})
        rpc["params"]["_meta"]["io.mcpguard/operationId"] = operation
        status, reply = exchange(port, rpc, {"Authorization": "Bearer " + token,
                                "traceparent": f"00-{trace_ids[identity]}-1234567890abcdef-01"})
        assert reply["jsonrpc"] == "2.0" and reply["id"] == identity
        if status == 200:
            assert reply["result"]["resultType"] == "complete" and not reply["result"].get("isError")
            return status, None
        return status, reply["error"]["data"]["reason"]

    def snapshot(port, phase):
        status, view = request(admin, "/state")
        assert status == 200
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1)) as observer:
            ledger = observer.execute("SELECT operation_key,scope,state FROM operation_ledger_v1 ORDER BY state").fetchall()
        sample = {"phase": phase, "elapsed_ns": monotonic_ns() - start, "state": view, "ledger": ledger,
                  "metrics": metrics(port), "writes": list(Counter.writes)}
        events.append(sample)
        return sample

    def idle(port):
        current = metrics(port)
        return current if all(current[key] == 0 for key in ZERO_AT_DRAIN) else None

    with gateway_process(str(binary), env=gated) as port, ThreadPoolExecutor(2) as pool:
        assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
        approval(str(binary), db, TOOL, pins(db, "@registry/" + TOOL, 0)[1])
        assert lease(admin, initial, "owner") == 204
        held = pool.submit(call, port, ALPHA, "held", "same")
        barrier = acquire_gate(fifo)
        try:
            committed = snapshot(port, "permit-committed")
            [permit] = committed["ledger"]
            assert permit[2] == 1 and not held.done() and not Counter.writes
            assert committed["state"]["write_lease_active"] and committed["metrics"]["mcpguard_pin_worker_pending"] == 1
            published = finish(admin, "/reload", "published")
            assert published["config_sha256"] == digest(candidate) and not published["write_lease_active"]
            old_reply = held.result(timeout=3)
            assert old_reply == (403, "principal_authorization_revoked"), old_reply
            assert probe(port, ALPHA)[0] == 401 and probe(port, ROTATED) == [200, "owner", "new", "new"]
            wait(lambda: metrics(port)["mcpguard_proxy_request_contexts"] == 0)
            revoked = snapshot(port, "caller-revoked-and-released")
            assert revoked["metrics"]["mcpguard_pin_worker_pending"] == 1 and revoked["ledger"] == [permit]
            assert lease(admin, candidate, "owner") == 204
            repeat = pool.submit(call, port, ROTATED, "new-request", "same")
            wait(lambda: metrics(port)["mcpguard_pin_worker_pending"] == 2)
            overlap = snapshot(port, "new-lease-and-demand")
            assert overlap["state"]["write_lease_active"] and overlap["metrics"]["mcpguard_proxy_request_contexts"] == 1
            assert not repeat.done() and not Counter.writes and overlap["ledger"] == [permit]
        finally:
            os.write(barrier, b"1")
            os.close(barrier)
        repeat_reply = repeat.result(timeout=3)
        assert repeat_reply == (409, "operation_scope_conflict"), repeat_reply
        wait(lambda: idle(port))
        cancelled = snapshot(port, "late-callback-drained")
        assert cancelled["ledger"] == [(permit[0], permit[1], 5)] and not Counter.writes
        assert all(cancelled["metrics"][key] == 0 for key in ZERO_AT_DRAIN)
        assert lease(admin, candidate, "owner") == 204
        assert call(port, ROTATED, "fresh", "new-operation") == (200, None)
        wait(lambda: idle(port))
        assert Counter.writes == [("fresh", 1)]

    with gateway_process(str(binary), env=env) as restarted:
        assert probe(restarted, ALPHA)[0] == 401 and probe(restarted, ROTATED)[0] == 200
        assert lease(admin, candidate, "owner") == 204
        assert call(restarted, ROTATED, "after-restart", "same") == (409, "operation_scope_conflict")
        wait(lambda: idle(restarted))
        final = snapshot(restarted, "owner-restarted")
        assert [row[2] for row in final["ledger"]] == [3, 5] and final["ledger"][-1] == cancelled["ledger"][0]
        assert Counter.writes == [("fresh", 1)]
    rows = list(read_rows([trace]))
    for identity, trace_id in trace_ids.items():
        [terminal] = [row for row in rows if row["trace_id"] == trace_id and row["event"] == "mcp.gateway.receive"]
        assert terminal["attributes"]["mcpguard.authorization.generation"] == ("old" if identity == "held" else "new")
        children = [row for row in rows if row["trace_id"] == trace_id and row["event"] == "mcp.upstream.request"]
        assert [row["attributes"]["mcp.method"] for row in children] == (
            ["tools/list", "tools/call"] if identity == "fresh" else ["tools/list"])
    report = {"old_request": old_reply, "same_operation_new_credential": repeat_reply, "post_restart_states": [3, 5],
              "observed_writes": Counter.writes, "stale_request_dispatches": 0, "trace_ids": trace_ids}
    write(output / "observations.json", events)
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
              "gate_sha256": digest(gate), "gate_source_sha256": digest(Path(__file__).with_name("l7_permit_gate.c")),
              "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("gate", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="l7-permit-") as tmp, documents_server(Counter) as peer:
        native = Path(tmp)
        output = args.output or native / "evidence"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), args.gate.resolve(strict=True), native, output, peer)
