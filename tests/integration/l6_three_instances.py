"""Measure three isolated gateways during a lost controller receipt and partial propagation."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
from time import monotonic_ns

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from p3_mrtr_registry import Right
from s2_principals import ALPHA, ROTATED, principal, write
from s6_operation_fence import Counter
from s7_publication import lease, probe
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN, finish, request
from u3_approval_worker import acquire_gate, preload
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins


WRITE = "writer__append"
READ = "right__search"
NAMES = ("owner", "replica-a", "replica-b")


def submit_without_receipt(admin):
    with closing(HTTPConnection("127.0.0.1", admin, timeout=2)) as client:
        client.request("POST", "/reload", headers={"Authorization": "Bearer " + ADMIN})
        print(monotonic_ns(), flush=True)
        # The parent will kill this test controller after observing publication independently.
        select.select([sys.stdin], [], [], 6)


def recover_controller(admin_ports, desired_sha):
    states = {}
    for expected, port in zip(NAMES, admin_ports, strict=True):
        try:
            status, state = request(port, "/state")
        except ConnectionRefusedError:
            states[expected] = {"reachable": False}
            continue
        assert status == 200 and state["instance_id"] == expected
        update = state["config_sha256"] != desired_sha
        if update:
            state = finish(port, "/reload", "published")
        assert state["config_sha256"] == desired_sha
        states[expected] = {"reachable": True, "submitted_update": update, "view": state}
    print(json.dumps({"pid": os.getpid(), "instances": states}))


def verify(binary, gate, root, output, peers):
    policy, mrtr, initial, candidate, revoke = (output / name for name in (
        "policy.json", "mrtr.json", "initial.json", "candidate.json", "revoke.json"))
    write(policy, {"rules": []})
    write(mrtr, {"tools": [{"tool": READ, "pending": 3, "per_client": 2}]})
    write(revoke, [READ])
    for path, stage, credential, generation in ((initial, "a", ALPHA, 2), (candidate, "b", ROTATED, 3)):
        auth = {**principal("customer", "tenant", credential, [READ, WRITE], False), "credential_generation": generation}
        write(path, {"schema_version": 2, "config_version": "route-" + stage,
                     "upstreams": [entry("writer", peers[0], {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"}),
                                   entry("right", peers[1], {"name": "search", "effect": "READ_ONLY"})],
                     "authorization": {"authorization_generation": "auth-" + stage, "principals": [auth]}})
    base = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
            "MCPGUARD_POLICY": str(policy), "MCPGUARD_ROUTE_CONFIG": str(initial),
            "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ADMIN_TOKEN": ADMIN, "MCPGUARD_REVOKE": str(revoke),
            "MCPGUARD_WRITE_OWNER": "owner", "MCPGUARD_OPERATION_LEDGER": "on", "MCPGUARD_MRTR_CONFIG": str(mrtr)}
    with ExitStack() as held:
        admin_ports = []
        for _ in NAMES:
            listener = held.enter_context(closing(socket.socket()))
            listener.bind(("127.0.0.1", 0))
            admin_ports.append(listener.getsockname()[1])
    fifo = root / "held-write.fifo"
    os.mkfifo(fifo)
    started = monotonic_ns()
    events = []

    def note(case, **data):
        events.append({"event": case, "elapsed_ns": monotonic_ns() - started, **data})

    def mutate(port, request_id, op_id, token, expected, reason=None):
        call = message("tools/call", request_id, name=WRITE, arguments={"value": 1})
        call["params"]["_meta"]["io.mcpguard/operationId"] = op_id
        status, body = exchange(port, call, {"Authorization": "Bearer " + token})
        assert status == expected and body["id"] == request_id and body["jsonrpc"] == "2.0", body
        if reason:
            assert body["error"]["data"]["reason"] == reason, body
        else:
            assert body["result"]["resultType"] == "complete"
        note(request_id, status=status, reason=reason)

    def search(port, request_id, token, **extra):
        call = message("tools/call", request_id, name=READ, arguments={"query": "same"}, **extra)
        status, body = exchange(port, call, {"Authorization": "Bearer " + token})
        assert body["id"] == request_id and body["jsonrpc"] == "2.0"
        note(request_id, status=status)
        return status, body

    def recover():
        value = subprocess.check_output([sys.executable, "-B", __file__, "--recover",
                                         *map(str, admin_ports), digest(candidate)], timeout=8, text=True)
        result = json.loads(value)
        note("controller-view", **result)
        return result["instances"]

    with ExitStack() as stack:
        ports = []
        for index, (name, admin) in enumerate(zip(NAMES, admin_ports, strict=True)):
            baseline = root / (name + "-pins.sqlite")
            env = {**base, "MCPGUARD_INSTANCE_ID": name, "MCPGUARD_ADMIN_PORT": str(admin),
                   "MCPGUARD_ROUTE_STATE": str(root / (name + "-state.sqlite")), "MCPGUARD_BASELINES": str(baseline)}
            if not index:
                owner = env
                env = {**env, "LD_PRELOAD": preload(str(binary), str(gate)), "MCPGUARD_TEST_SQLITE_GATE": str(fifo),
                       "MCPGUARD_TEST_LEDGER_GATE": "1"}
            port = stack.enter_context(gateway_process(str(binary), env=env))
            ports.append(port)
            assert probe(port, ALPHA) == [200, name, "route-a", "auth-a"]
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            for tool in (WRITE, READ):
                approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])

        primary, a, b = ports
        admin = admin_ports[0]
        assert lease(admin, initial, "owner") == 204
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(mutate, primary, "late", "pending", ALPHA, 503, "write_lease_unavailable")
            blocked = acquire_gate(fifo)
            try:
                assert request(admin, "/state")[1]["write_lease_active"]
                wait(lambda: not request(admin, "/state")[1]["write_lease_active"], seconds=2)
                assert not future.done() and not Counter.writes
            finally:
                os.close(blocked)
            future.result(timeout=3)
        assert lease(admin, initial, "owner") == 204
        mutate(primary, "initial", "first-op", ALPHA, 200)
        for name, port in zip(NAMES[1:], ports[1:], strict=True):
            mutate(port, name, "first-op", ALPHA, 503, "write_owner_mismatch")
        assert Counter.writes == [("initial", 1)]

        # This process runs in its own network namespace. Only the third management port is isolated.
        rule = ["OUTPUT", "-o", "lo", "-p", "tcp", "-d", "127.0.0.1", "--dport", str(admin_ports[2]), "-j", "REJECT",
                "--reject-with", "tcp-reset"]
        subprocess.run(["iptables", "-I", *rule], check=True, timeout=3)
        try:
            with subprocess.Popen([sys.executable, "-B", __file__, "--send", str(admin)], text=True,
                                  stdout=subprocess.PIPE, stdin=subprocess.PIPE) as controller:
                try:
                    assert select.select([controller.stdout], [], [], 5)[0]
                    sent_at = int(controller.stdout.readline())
                    note("receipt-unread", pid=controller.pid, sent_ns=sent_at - started)
                    wait(lambda: request(admin, "/state")[1]["config_sha256"] == digest(candidate))
                    assert controller.poll() is None
                finally:
                    controller.kill()
                    assert controller.wait(timeout=3) == -9
                note("submit-controller-exit", return_code=controller.returncode)
            assert probe(primary, ROTATED) == [200, "owner", "route-b", "auth-b"]
            assert probe(b, ALPHA) == [200, "replica-b", "route-a", "auth-a"]
            note("data-plane-divergent")
            states = recover()
            assert states["owner"]["view"]["submitted"] == 1 and not states["owner"]["submitted_update"]
            assert states["replica-a"]["submitted_update"] and not states["replica-b"]["reachable"]
            assert probe(a, ROTATED)[0] == 200 and probe(b, ALPHA)[0] == 200
            assert probe(b, ROTATED)[0] == 401
            mutate(b, "stale-replica", "first-op", ALPHA, 503, "write_owner_mismatch")
        finally:
            subprocess.run(["iptables", "-D", *rule], check=True, timeout=3)
        states = recover()
        assert [states[name]["submitted_update"] for name in NAMES] == [False, False, True]
        assert all(probe(port, ROTATED) == [200, name, "route-b", "auth-b"]
                   and probe(port, ALPHA)[0] == 401 for name, port in zip(NAMES, ports, strict=True))
        note("data-plane-converged")
        status, first = search(a, "issue", ROTATED)
        assert status == 200
        ticket = first["result"]["requestState"]
        assert search(b, "foreign", ROTATED, requestState=ticket)[0] == 400
        status, final = search(a, "consume", ROTATED, requestState=ticket)
        assert status == 200 and final["result"]["structuredContent"] == {"continued": True}
        assert [identity for identity, _ in Right.business] == ["issue", "consume"]

        note("revoke-start")
        for name, control, port in zip(NAMES, admin_ports, ports, strict=True):
            state = finish(control, "/revoke", "published")
            status, denied = search(port, "revoked-" + name, ROTATED)
            assert status == 403 and denied["error"]["data"]["reason"] == "tool_revoked"
            note("revocation-observed", name=name, generation=state["revocation_generation"])
        assert len({entry["generation"] for entry in events if entry["event"] == "revocation-observed"}) == 1
        assert lease(admin, candidate, "owner", [READ]) == 204
        mutate(primary, "previous-op", "first-op", ROTATED, 409, "operation_scope_conflict")
        mutate(primary, "second", "second-op", ROTATED, 200)
    with gateway_process(str(binary), env=owner) as restarted:
        assert probe(restarted, ROTATED)[0] == 200 and probe(restarted, ALPHA)[0] == 401
        assert search(restarted, "restored-revocation", ROTATED)[0] == 403
        mutate(restarted, "restored-owner", "second-op", ROTATED, 503, "write_lease_unavailable")
        assert lease(admin, candidate, "owner", [READ]) == 204
        mutate(restarted, "restored-repeat", "second-op", ROTATED, 409, "operation_already_recorded")
    assert Counter.writes == [("initial", 1), ("second", 1)]
    marks = {item["event"]: item["elapsed_ns"] for item in events}
    report = {"namespace": os.readlink("/proc/self/ns/net"), "instances": list(NAMES), "controller_receipt_read": False,
              "dispatches": Counter.writes, "actions_under_wrong_owner": 0,
              "submit_to_observed_convergence_ns": marks["data-plane-converged"] - (sent_at - started),
              "observed_divergent_to_converged_ns": marks["data-plane-converged"] - marks["data-plane-divergent"],
              "sequential_revocation_window_ns": marks["revocation-observed"] - marks["revoke-start"]}
    write(output / "report.json", report)
    write(output / "events.json", events)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "gate_sha256": digest(gate),
        "runner_sha256": digest(Path(__file__)), "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--send"]:
        submit_without_receipt(int(sys.argv[2]))
    elif sys.argv[1:2] == ["--recover"]:
        recover_controller(list(map(int, sys.argv[2:5])), sys.argv[5])
    else:
        cli = argparse.ArgumentParser(description=__doc__)
        cli.add_argument("gateway", type=Path)
        cli.add_argument("gate", type=Path)
        cli.add_argument("output", type=Path)
        args = cli.parse_args()
        if os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
            cli.error("Use unshare --net --fork in a dedicated WSL process")
        if {name for _, name in socket.if_nameindex()} != {"lo"}:
            cli.error("Expected an isolated loopback-only namespace")
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True, timeout=3)
        args.output.mkdir()
        with (tempfile.TemporaryDirectory(prefix="l6-three-") as tmp, documents_server(Counter) as writer,
              documents_server(Right) as reader):
            verify(args.gateway.resolve(strict=True), args.gate.resolve(strict=True), Path(tmp), args.output, [writer, reader])
