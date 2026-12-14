"""Exercise adaptive catalog admission against actual loopback calls and held replies."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import socket
import tempfile
from time import monotonic_ns, sleep

from l2_catalog_branches import Peer, Right, call, catalog, checked_catalog, drained, launch_env, open_catalog
from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_registry import entry, pins, publish
from u3_policy_snapshot import change
from u9_telemetry_backoff import metrics


ADAPTIVE = "adaptive-branch"
NAMES = ["left__search", "right__search"]


class Left(Peer):
    def dispatch(self, request):
        if request["id"] == "long-sample" and request["method"] == "tools/call":
            sleep(.72)
        super().dispatch(request)


def check_call(reply, identity):
    status, body = reply
    assert status == 200 and body["id"] == identity, (identity, status, body.get("error"))
    assert body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"


def finish(port, limit, slots):
    state = drained(port)
    assert not state["mcpguard_proxy_request_contexts"]
    assert state["mcpguard_proxy_active_peak"] <= limit
    for route, capacity in (("left", 1), ("right", slots)):
        suffix = '{server="' + route + '"}'
        assert not state["mcpguard_upstream_slots" + suffix]
        assert state["mcpguard_upstream_slots_peak" + suffix] <= capacity
    return {"active_peak": state["mcpguard_proxy_active_peak"], "queued_peak": state["mcpguard_proxy_queued_peak"],
            "admitted": state["mcpguard_proxy_admitted_total"], "cancelled": state["mcpguard_proxy_queue_cancelled_total"],
            "timeouts": state['mcpguard_response_reason_total{reason="gateway_queue_timeout"}'],
            "right_catalog": list(Right.lists), "left_catalog": list(Left.lists),
            "right_calls": list(Right.calls), "left_calls": list(Left.calls)}


def barrier(binary, routes, policy, scenario):
    Left.reset()
    Right.reset()
    limit = 2 if scenario == "global" else 3
    expires = scenario in ("budget", "surprise")
    env = {**launch_env(routes, queue=1 if scenario == "cold" else 3,
                        queue_ms=500 if expires else 2500, global_limit=limit),
           "MCPGUARD_QUEUE_POLICY": policy}
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(3) as pool:
        if scenario != "cold":
            sample = "long-sample" if scenario == "budget" else "short-sample"
            check_call(call(port, sample, "left"), sample)
            checked_catalog(catalog(port, "warm"), NAMES)
            drained(port)
            Left.lists.clear()
            Right.lists.clear()
        Left.hold = ("holder", "tools/call")
        holder = pool.submit(call, port, "holder", "left")
        try:
            assert Left.held.wait(2)
            listing = pool.submit(catalog, port, "listing")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1, seconds=1)
            queued_at = monotonic_ns()
            if scenario == "budget":
                # Separate the two expiry ticks so the older listing can time out first.
                sleep(.15)
            gap = monotonic_ns() - queued_at
            fast = pool.submit(call, port, "peer", "right")
            delayed = policy == "disjoint" or scenario == "last-slot"
            if delayed:
                wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 2, seconds=1)
                assert Right.calls == [] and not fast.done()
            else:
                check_call(fast.result(timeout=2), "peer")
                assert not listing.done()
            early = policy == "branch" or scenario in ("parallel", "surprise")
            if early:
                wait(lambda: Right.lists == ["listing"], seconds=1)
            assert not holder.done() and not Left.lists and Right.lists == (["listing"] if early else [])
            before = {"fast_done": fast.done(), "early_right": len(Right.lists), "offer_gap_ns": gap}
            if expires:
                status, body = listing.result(timeout=2)
                assert status == 503 and body["id"] == "listing"
                assert body["error"]["message"] == "Gateway queue wait exceeded"
        finally:
            Left.allow.set()
        check_call(holder.result(timeout=2), "holder")
        check_call(fast.result(timeout=2), "peer")
        if not expires:
            reply = listing.result(timeout=2)
            assert reply[1]["id"] == "listing"
            checked_catalog(reply, NAMES)
        end = finish(port, limit, 1 if scenario == "last-slot" else 2)
        assert end["timeouts"] == int(expires)
        assert Left.lists == ([] if expires else ["listing"])
        assert Right.lists == (["listing"] if early or not expires else []) and Right.calls == ["peer"]
        return {"policy": policy, "scenario": scenario, "before_release": before, "final": end}


def cancel(binary, routes):
    Left.reset()
    Right.reset()
    env = {**launch_env(routes, queue=1, global_limit=3), "MCPGUARD_QUEUE_POLICY": ADAPTIVE}
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as pool:
        check_call(call(port, "seed", "left"), "seed")
        checked_catalog(catalog(port, "warm"), NAMES)
        Left.hold, Right.hold = ("holder", "tools/call"), ("cancel", "tools/list")
        holder = pool.submit(call, port, "holder", "left")
        try:
            assert Left.held.wait(2)
            with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as client:
                open_catalog(client, "cancel")
                assert Right.held.wait(2)
                assert catalog(port, "full")[0] == 503
                client.sock.shutdown(socket.SHUT_RDWR)
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 0)
            check_call(call(port, "after", "right"), "after")
        finally:
            Left.allow.set()
            Right.allow.set()
        check_call(holder.result(timeout=2), "holder")
        assert Right.released.wait(2)
        end = finish(port, 3, 2)
        assert end["cancelled"] == 1 and Right.lists == ["warm", "cancel"] and Left.lists == ["warm"]
        return end


def queued_borrow(binary, routes):
    Left.reset()
    Right.reset()
    Left.hold, Right.hold = ("holder", "tools/call"), ("first", "tools/call")
    env = {**launch_env(routes, queue=2, global_limit=3), "MCPGUARD_QUEUE_POLICY": ADAPTIVE}
    with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(4) as pool:
        holder = pool.submit(call, port, "holder", "left")
        first = pool.submit(call, port, "first", "right")
        try:
            assert Left.held.wait(2) and Right.held.wait(2)
            listing = pool.submit(catalog, port, "waiting")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
            other = pool.submit(call, port, "second", "right")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 2)
            assert Right.calls == ["first"] and not Right.lists
            Right.allow.set()
            check_call(first.result(timeout=1), "first")
            check_call(other.result(timeout=1), "second")
            assert not listing.done() and not Right.lists and not Left.lists
        finally:
            Left.allow.set()
            Right.allow.set()
        check_call(holder.result(timeout=2), "holder")
        checked_catalog(listing.result(timeout=2), NAMES)
        end = finish(port, 3, 2)
        assert end["queued_peak"] == 2 and Left.lists == Right.lists == ["waiting"]
        return end


def protected(binary, root, routes, bindings):
    Left.reset()
    Right.reset()
    candidate, policy, db = (root / filename for filename in ("next.json", "policy.json", "pins.sqlite"))
    current = {"schema_version": 2, "config_version": "v1", "upstreams": bindings,
               "authorization": {"authorization_generation": "v1", "tenant_limits": {"shared": 1}, "principals": [
                   principal("owner", "separate", ALPHA, NAMES, False),
                   {**principal("reader", "shared", BETA, [NAMES[1]], False), "max_outstanding": 1},
                   principal("peer", "shared", ROTATED, [NAMES[1]], False)]}}
    write(routes, current)
    replacement = deepcopy(current)
    replacement["config_version"] = replacement["authorization"]["authorization_generation"] = "v2"
    replacement["authorization"]["principals"].pop(1)
    write(candidate, replacement)
    write(policy, {"rules": []})
    env = {**launch_env(routes, queue=3, global_limit=3), "MCPGUARD_QUEUE_POLICY": ADAPTIVE,
           "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(db),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(root / "state.sqlite")}
    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(2) as pool:
        checked_catalog(catalog(port, "enroll", ALPHA), [])
        for name in NAMES:
            approval(str(binary), db, name, pins(db, "@registry/" + name, 0)[1])
        checked_catalog(catalog(port, "scope", BETA), [NAMES[1]])
        check_call(call(port, "seed", "left", ALPHA), "seed")
        Left.hold = ("holder", "tools/call")
        holder = pool.submit(call, port, "holder", "left", ALPHA)
        try:
            assert Left.held.wait(2)
            pending = pool.submit(catalog, port, "pending", BETA)
            wait(lambda: "pending" in Right.lists and metrics(port)["mcpguard_proxy_active_requests"] == 1)
            assert call(port, "quota", "right", BETA)[0] == 503
            assert call(port, "sibling", "right", ROTATED)[0] == 503
            assert Right.calls == []
            change(port, pid, signal.SIGHUP, "published")
            status, body = pending.result(timeout=2)
            assert status == 403 and body["error"]["data"]["reason"] == "principal_authorization_revoked"
            assert catalog(port, "old", BETA)[0] == 401
            replacement_list = pool.submit(catalog, port, "new", ALPHA)
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
            check_call(call(port, "borrow", "right", ROTATED), "borrow")
            assert "borrow" in Right.lists and "new" not in Right.lists
        finally:
            Left.allow.set()
        check_call(holder.result(timeout=2), "holder")
        checked_catalog(replacement_list.result(timeout=2), NAMES)
        assert "pending" not in Left.lists and Right.calls == ["borrow"]
        Right.mutate = True
        checked_catalog(catalog(port, "changed", ALPHA), [NAMES[0]])
        state = metrics(port)
        assert all(state[f'mcpguard_response_reason_total{{reason="gateway_{key}_limit"}}'] == 1
                   for key in ("principal", "tenant"))
        return finish(port, 3, 2)


def run(binary, root):
    routes = root / "routes.json"
    with documents_server(Left) as left, documents_server(Right) as right:
        bindings = [entry("left", left, max_active=1), entry("right", right, max_active=2)]
        publish(routes, *bindings)
        cases = [barrier(binary, routes, policy, "budget") for policy in ("disjoint", "branch", ADAPTIVE)]
        cases.extend(barrier(binary, routes, ADAPTIVE, case) for case in ("cold", "parallel", "surprise", "global"))
        cancelled = cancel(binary, routes)
        borrowed = queued_borrow(binary, routes)
        publish(routes, bindings[0], entry("right", right, max_active=1))
        cases.append(barrier(binary, routes, ADAPTIVE, "last-slot"))
        secured = protected(binary, root, routes, bindings)
    return {"gateway_sha256": digest(binary), "fixture_sha256": digest(Path(__file__)),
            "barriers": cases, "cancel": cancelled, "queued_borrow": borrowed, "full_security": secured}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="r3-admission-") as scratch:
        report = run(args.gateway.resolve(strict=True), Path(scratch))
    if args.output:
        args.output.mkdir()
        write(args.output / "report.json", report)
    print(json.dumps(report))
