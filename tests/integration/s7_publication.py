"""Exercise separate local gateways and independent control and data-plane acknowledgements."""
import argparse
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from time import monotonic_ns, sleep

from m1 import documents_server, gateway_process
from m4 import env_for
from p3_mrtr_registry import Left, Right
from s2_principals import ALPHA, ROTATED, principal, write
from s6_operation_fence import Counter
from tools.v2_stream_experiment import digest, tree_hash
from u3_admin import ADMIN, request
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u3_snapshot import wait_for
from agents.deterministic import VERSION, exchange, message


def probe(port, credential):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
        client.request("POST", "/mcp", json.dumps(message("server/discover", "data-plane")), {
            "Authorization": "Bearer " + credential, "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json", "MCP-Protocol-Version": VERSION, "Mcp-Method": "server/discover",
            "Mcpguard-Instance-Id": "untrusted-client-value", "Mcpguard-Authorization-Generation": "spoofed",
        })
        response = client.getresponse()
        observed = [response.status, response.getheader("Mcpguard-Instance-Id"),
                    response.getheader("Mcpguard-Config-Version"),
                    response.getheader("Mcpguard-Authorization-Generation")]
        response.read()
        return observed


def lease(admin, document, instance, revocations=()):
    scope = sha256(b"".join(name.encode() + b"\0" for name in sorted(revocations))).hexdigest()
    body = json.dumps({"instance_id": instance, "config_sha256": digest(document), "revocation_generation": scope})
    with closing(HTTPConnection("127.0.0.1", admin, timeout=3)) as client:
        client.request("POST", "/write-lease", body, {"Authorization": "Bearer " + ADMIN, "Content-Type": "application/json"})
        response = client.getresponse()
        response.read()
        return response.status


def verify(binary, output, root, left, right, writer, parent_netns):
    routes, policy, mrtr = (output / name for name in ("routes.json", "policy.json", "mrtr.json"))
    tool = "right__search"
    write_tool = "writer__append"
    actor = principal("caller", "tenant", ALPHA, ["left__search", tool, write_tool], True)
    original = {"schema_version": 2, "config_version": "config-1", "upstreams": [
        entry("left", left), entry("right", right, {"name": "search", "effect": "READ_ONLY"}),
        entry("writer", writer, {"name": "append", "effect": "NON_IDEMPOTENT_WRITE"})],
        "authorization": {"authorization_generation": "auth-1", "principals": [actor]}}
    rotated = deepcopy(original)
    rotated["config_version"] = "config-2"
    rotated["authorization"] = {"authorization_generation": "auth-2", "principals": [
        {**principal("caller", "tenant", ROTATED, [tool, write_tool], True), "credential_generation": 3}]}
    malformed = {**rotated, "authorization": {**rotated["authorization"], "authorization_generation": "auth-1"}}
    write(routes, original)
    write(policy, {"rules": []})
    write(mrtr, {"tools": [{"tool": tool, "pending": 3, "per_client": 2}]})
    events = []
    start = monotonic_ns()

    def record(label, value):
        events.append({"event": label, "elapsed_ns": monotonic_ns() - start, "observed": value})

    def observe(admin, command, label, expected):
        record(label + ".sent", command)
        status, body = request(admin, command, "POST")
        assert status == 202
        ticket = body["ticket"]
        record(label + ".received", ticket)
        wait_for(lambda: request(admin, "/state")[1]["completed"] == ticket)
        status, view = request(admin, "/state")
        assert status == 200 and view["submitted"] == ticket and view["result"] == expected, view
        record(label + ".completed", view)
        return view

    def call(port, identity, token=ALPHA, **params):
        return exchange(port, message("tools/call", identity, name=tool, arguments={"query": "same"}, **params),
                        {"Authorization": "Bearer " + token})

    def mutate(port, identity, operation, token=ALPHA, expected=200, reason=None):
        payload = message("tools/call", identity, name=write_tool, arguments={"value": 1})
        payload["params"]["_meta"]["io.mcpguard/operationId"] = operation
        status, result = exchange(port, payload, {"Authorization": "Bearer " + token})
        assert status == expected, (status, result)
        if reason:
            assert result["error"]["data"]["reason"] == reason, result

    placements = []
    with closing(socket.socket()) as first, closing(socket.socket()) as second:
        for identity, reserved in (("gateway-a", first), ("gateway-b", second)):
            reserved.bind(("127.0.0.1", 0))
            admin = reserved.getsockname()[1]
            baseline, state = root / (identity + "-pins.sqlite"), root / (identity + "-state.sqlite")
            candidate, revoke, trace = (output / (identity + suffix) for suffix in
                                        ("-candidate.json", "-revoke.json", "-trace.jsonl"))
            write(revoke, [tool])
            env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
                   "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_MRTR_CONFIG": str(mrtr),
                   "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_ROUTE_RELOAD": str(candidate),
                   "MCPGUARD_ROUTE_STATE": str(state), "MCPGUARD_REVOKE": str(revoke),
                   "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
                   "MCPGUARD_INSTANCE_ID": identity, "MCPGUARD_TRACE_LOG": str(trace),
                   "MCPGUARD_WRITE_OWNER": "gateway-a", "MCPGUARD_OPERATION_LEDGER": "on"}
            placements.append((env, admin, baseline, candidate, trace))
    (env_a, admin_a, pin_a, candidate_a, trace_a), (env_b, admin_b, pin_b, candidate_b, trace_b) = placements

    with gateway_process(str(binary), env=env_a) as a, gateway_process(str(binary), env=env_b) as b:
        assert a != b
        for port, admin, baseline, identity in ((a, admin_a, pin_a, "gateway-a"), (b, admin_b, pin_b, "gateway-b")):
            assert probe(port, ALPHA) == [200, identity, "config-1", "auth-1"]
            assert probe(port, ROTATED) == [401, None, None, None]
            assert request(admin, "/state", token=ALPHA)[0] == 401
            state = request(admin, "/state")[1]
            assert state["instance_id"] == identity and state["config_sha256"] == digest(routes)
            assert state["revocation_generation"] == sha256(b"").hexdigest()
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            for registered in (tool, write_tool):
                approval(str(binary), baseline, registered, pins(baseline, "@registry/" + registered, 0)[1])
        mutate(a, "before-lease", "once", expected=503, reason="write_lease_unavailable")
        assert lease(admin_b, routes, "gateway-b") == 409
        assert lease(admin_b, routes, "gateway-a") == 409
        assert lease(admin_a, routes, "gateway-a") == 204
        mutate(a, "initial-write", "once")
        mutate(b, "same-operation-other-gateway", "once", expected=503, reason="write_owner_mismatch")
        if parent_netns:
            rule = ["OUTPUT", "-o", "lo", "-d", "127.0.0.1", "-p", "tcp", "--dport", str(admin_a), "-j", "REJECT"]
            subprocess.run(["iptables", "-I", *rule], check=True, timeout=5)
            try:
                try:
                    request(admin_a, "/state")
                except OSError as error:
                    record("control.network_unreachable", {"errno": error.errno})
                else:
                    raise AssertionError("Control traffic was not isolated")
                sleep(1.05)
                mutate(a, "controller-partitioned", "after-expiry", expected=503, reason="write_lease_unavailable")
                assert probe(a, ALPHA)[0] == 200 and probe(b, ALPHA)[0] == 200
                record("data.healthy_while_control_unreachable", {"write": 503, "discovery": [200, 200]})
            finally:
                subprocess.run(["iptables", "-D", *rule], check=True, timeout=5)
            assert request(admin_a, "/state")[0] == 200
        else:
            until = monotonic_ns() + 2_000_000_000
            while request(admin_a, "/state")[1]["write_lease_active"]:
                assert monotonic_ns() < until
                sleep(.025)
            mutate(a, "controller-quiet", "after-expiry", expected=503, reason="write_lease_unavailable")
            assert probe(a, ALPHA)[0] == 200
            record("lease.expired", {"write": 503, "discovery": 200})
        status, result = call(a, "issue-at-a")
        assert status == 200
        ticket = result["result"]["requestState"]
        assert call(b, "foreign-ticket", requestState=ticket)[0] == 400
        assert call(a, "continue-at-a", requestState=ticket)[0] == 200
        assert [row[0] for row in Right.business] == ["issue-at-a", "continue-at-a"]

        write(candidate_a, rotated)
        write(candidate_b, malformed)
        state_a = observe(admin_a, "/reload", "a.rotation", "published")
        state_b = observe(admin_b, "/reload", "b.invalid", "rejected")
        assert state_a["config_sha256"] == digest(candidate_a) and state_a["authorization_generation"] == "auth-2"
        assert state_b["config_sha256"] == digest(routes) and state_b["failure_reason"] == "invalid_transition"
        assert lease(admin_a, routes, "gateway-a") == 409
        mutate(a, "stale-controller", "must-wait", ROTATED, 503, "write_lease_unavailable")
        assert probe(a, ALPHA) == [401, None, None, None] and probe(b, ROTATED) == [401, None, None, None]
        divergence = [probe(a, ROTATED), probe(b, ALPHA)]
        assert divergence == [[200, "gateway-a", "config-2", "auth-2"], [200, "gateway-b", "config-1", "auth-1"]]
        record("data.divergent", divergence)

        write(candidate_b, rotated)
        state_b = observe(admin_b, "/reload", "b.repair", "published")
        assert state_b["config_sha256"] == state_a["config_sha256"] and "failure_reason" not in state_b
        assert probe(b, ALPHA) == [401, None, None, None]
        converged = [probe(a, ROTATED), probe(b, ROTATED)]
        assert converged == [[200, "gateway-a", "config-2", "auth-2"], [200, "gateway-b", "config-2", "auth-2"]]
        record("data.converged", converged)
        assert lease(admin_a, candidate_a, "gateway-a") == 204
        mutate(a, "cross-generation-replay", "once", ROTATED, 409, "operation_scope_conflict")
        mutate(a, "after-convergence", "next", ROTATED)
        assert observe(admin_a, "/reload", "a.rejected-repeat", "rejected")["write_lease_active"] is False
        mutate(a, "after-rejected-transition", "blocked-repeat", ROTATED, 503, "write_lease_unavailable")

        revoke_a = observe(admin_a, "/revoke", "a.revocation", "published")
        assert call(a, "revoked", ROTATED)[0] == 403
        assert lease(admin_a, candidate_a, "gateway-a") == 409
        mutate(a, "stale-revocation", "next-revoke", ROTATED, 503, "write_lease_unavailable")
        revoke_b = observe(admin_b, "/revoke", "b.revocation", "published")
        assert call(b, "also-revoked", ROTATED)[0] == 403
        assert revoke_a["revocation_generation"] == revoke_b["revocation_generation"] == sha256(tool.encode() + b"\0").hexdigest()
        assert lease(admin_a, candidate_a, "gateway-a", [tool]) == 204
        mutate(a, "after-revoke-sync", "next-revoke", ROTATED)

    with gateway_process(str(binary), env=env_b) as restarted:
        restart = request(admin_b, "/state")[1]
        assert restart["config_sha256"] == state_b["config_sha256"]
        assert restart["revocation_generation"] == revoke_b["revocation_generation"]
        assert probe(restarted, ROTATED) == [200, "gateway-b", "config-2", "auth-2"]
        assert probe(restarted, ALPHA) == [401, None, None, None]
        assert call(restarted, "revoked-after-restart", ROTATED)[0] == 403
        record("b.restored", restart)

    with gateway_process(str(binary), env=env_a) as restarted:
        assert lease(admin_a, candidate_a, "gateway-a") == 409
        mutate(restarted, "restart-no-lease", "next-revoke", ROTATED, 503, "write_lease_unavailable")
        assert lease(admin_a, candidate_a, "gateway-a", [tool]) == 204
        mutate(restarted, "restart-old-operation", "next-revoke", ROTATED, 409, "operation_already_recorded")

    for trace, instance in ((trace_a, "gateway-a"), (trace_b, "gateway-b")):
        attributes = [json.loads(line)["attributes"] for line in trace.read_text(encoding="utf-8").splitlines()]
        assert attributes and {item["mcpguard.instance.id"] for item in attributes} == {instance}
    assert [row[0] for row in Right.business] == ["issue-at-a", "continue-at-a"]
    assert Counter.writes == [("initial-write", 1), ("after-convergence", 1), ("after-revoke-sync", 1)]
    write(output / "events.json", events)
    marks = {item["event"]: item["elapsed_ns"] for item in events}
    report = {"gateway_sha256": digest(binary), "instances": 2, "independent_upstreams": 3,
              "divergence_observed": True, "convergence_verified_via_data_plane": True,
              "first_divergent_to_converged_ns": marks["data.converged"] - marks["data.divergent"],
              "cross_instance_ticket_dispatches": 0, "persisted_after_restart": True,
              "write_lease_failed_closed_after_controller_silence": True, "stale_revocation_lease_rejected": True,
              "actual_control_partition": bool(parent_netns), "network_namespace": str(Path("/proc/self/ns/net").readlink()),
              "cross_instance_duplicate_writes": 0, "actual_writes": Counter.writes}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--parent-netns")
    args = cli.parse_args()
    if args.parent_netns:
        if args.parent_netns == str(Path("/proc/self/ns/net").readlink()):
            cli.error("control partition requires a private network namespace")
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True, timeout=5)
    with (tempfile.TemporaryDirectory(prefix="s7-publication-") as temp,
          documents_server(Left) as left, documents_server(Right) as right, documents_server(Counter) as writer):
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root, left, right, writer, args.parent_netns)
