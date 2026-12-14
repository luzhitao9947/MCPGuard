"""Pair identical loopback traffic and a held route across two admission policies."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from time import monotonic_ns, sleep

from l2_catalog_branches import Left, Right, call, catalog, checked_catalog, drained, launch_env
from m1 import documents_server, gateway_process
from s2_principals import write
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import entry
from u9_telemetry_backoff import metrics


OFFSETS_MS = {"catalog": 25, "queued_check": 125, "peer": 200, "observe": 600, "release": 750}


def observe(binary, routes, policy):
    Left.reset()
    Right.reset()
    Left.hold = ("holder", "tools/call")
    settings = {**launch_env(routes, queue=4, queue_ms=3000, global_limit=2), "MCPGUARD_QUEUE_POLICY": policy}
    times = {}
    with gateway_process(str(binary), env=settings) as port, ThreadPoolExecutor(3) as pool:
        holder = pool.submit(call, port, "holder", "left")
        try:
            assert Left.held.wait(3)
            origin = monotonic_ns()

            def at(name):
                due = origin + OFFSETS_MS[name] * 1_000_000
                sleep(max(0, (due - monotonic_ns()) / 1e9))
                times[name] = monotonic_ns() - origin

            at("catalog")
            listing = pool.submit(catalog, port, "catalog")
            at("queued_check")
            assert metrics(port)["mcpguard_proxy_queued_requests"] == 1
            at("peer")
            fast = pool.submit(call, port, "peer", "right")
            at("observe")
            before = metrics(port)
            observed = {"fast_completed": fast.done(), "held_completed": holder.done(), "catalog_completed": listing.done(),
                        "left_calls": list(Left.calls), "right_calls": list(Right.calls),
                        "left_catalog": list(Left.lists), "right_catalog": list(Right.lists),
                        "queued": before["mcpguard_proxy_queued_requests"], "active": before["mcpguard_proxy_active_requests"]}
            assert not observed["held_completed"] and not observed["catalog_completed"]
            assert observed["left_calls"] == ["holder"] and observed["left_catalog"] == []
            assert before["mcpguard_proxy_offered_total"] == 3
            at("release")
        finally:
            Left.allow.set()

        replies = {"holder": holder.result(timeout=3), "catalog": listing.result(timeout=3), "peer": fast.result(timeout=3)}
        checked_catalog(replies["catalog"], ["left__search", "right__search"])
        for name in ("holder", "peer"):
            status, body = replies[name]
            assert status == 200 and body["id"] == name
            assert body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
        after = drained(port)
        for route in ("left", "right"):
            key = '{server="' + route + '"}'
            assert after["mcpguard_upstream_slots" + key] == 0
            assert after["mcpguard_upstream_slots_peak" + key] == 1
            assert after["mcpguard_upstream_slot_acquisitions_total" + key] == 2
            assert after["mcpguard_upstream_slot_occupied_ns_total" + key] > 0
        assert after["mcpguard_proxy_admitted_total"] == 3 and after["mcpguard_proxy_active_peak"] <= 2
        assert Left.calls == ["holder"] and Right.calls == ["peer"] and Left.lists == Right.lists == ["catalog"]
        return {"policy": policy, "offsets_ns": times, "before_release": observed, "metrics_before": before,
                "metrics_after": after, "replies": replies, "dispatches": {"left_calls": Left.calls, "right_calls": Right.calls,
                     "left_catalog": Left.lists, "right_catalog": Right.lists}}


def verify(binary, output):
    with documents_server(Left) as left, documents_server(Right) as right:
        routes = output / "routes.json"
        write(routes, {"schema_version": 2, "config_version": "paired", "upstreams": [
            entry("left", left, max_active=1), entry("right", right, max_active=1)]})
        by_policy = {}
        for policy in ("disjoint", "branch"):
            observation = observe(binary, routes, policy)
            write(output / (policy + ".json"), observation)
            by_policy[policy] = observation

    baseline, candidate = by_policy["disjoint"], by_policy["branch"]
    assert baseline["replies"] == candidate["replies"] and baseline["dispatches"] == candidate["dispatches"]
    first, second = baseline["before_release"], candidate["before_release"]
    assert first["queued"] == 2 and not first["fast_completed"] and first["right_calls"] == first["right_catalog"] == []
    assert second["queued"] == 1 and second["fast_completed"] and second["right_calls"] == ["peer"]
    assert second["right_catalog"] == ["catalog"] and first["active"] == second["active"] == 1
    report = {"planned_offsets_ms": OFFSETS_MS, "before_release": {policy: row["before_release"] for policy, row in by_policy.items()},
              "identical_rpc_replies": True, "dispatches_per_policy": candidate["dispatches"], "final_pending_per_policy": 0}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "peer_sha256": digest(Path(__file__).with_name("l2_catalog_branches.py")),
        "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="l2-same-work-") as temp:
        output = args.output or Path(temp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output)
