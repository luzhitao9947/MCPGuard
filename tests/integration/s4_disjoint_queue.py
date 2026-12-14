"""Measure queue isolation while a real local upstream holds its slot."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event
import time

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics


class Slow(DocumentsHandler):
    entered, release = Event(), Event()
    work = []

    def dispatch(self, request):
        if request["method"] == "tools/call":
            self.work.append(request["id"])
            if request["id"] == "holder":
                self.entered.set()
                assert self.release.wait(3)
        super().dispatch(request)


class Fast(OperationsHandler):
    work = []

    def fixture_reply(self, request_id, method, params):
        if method == "tools/call":
            self.work.append(request_id)
        super().fixture_reply(request_id, method, params)


def case(binary, mode, shared, global_limit, queue_limit=8):
    Slow.entered.clear()
    Slow.release.clear()
    Slow.work.clear()
    Fast.work.clear()
    env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_MAX_ACTIVE": str(global_limit), "MCPGUARD_MAX_QUEUE": str(queue_limit), "MCPGUARD_QUEUE_MS": "2000",
           "MCPGUARD_DOCUMENTS_ACTIVE": "1", "MCPGUARD_OPERATIONS_ACTIVE": "1"}
    if mode == "disjoint":
        env["MCPGUARD_QUEUE_POLICY"] = mode
    expected_bypass = mode == "disjoint" and not shared and global_limit > 1
    with (documents_server(Slow) as left, documents_server(Fast) as right,
          gateway_process(str(binary), left, right, env=env) as port, ThreadPoolExecutor(3) as pool):
        def rpc(identity, tool=None):
            method = "tools/call" if tool else "tools/list"
            params = {"name": tool, "arguments": {"query": "check"} if tool == "documents__search" else {"left": 1, "right": 2}}
            started = time.monotonic()
            reply, body = exchange(port, message(method, identity, **(params if tool else {})),
                                   {"Authorization": "Bearer " + TOKEN})
            assert reply == 200 and body["id"] == identity, (reply, body)
            return (time.monotonic() - started) * 1000

        holder = pool.submit(rpc, "holder", "documents__search")
        try:
            assert Slow.entered.wait(2)
            queued = pool.submit(rpc, "older", None if shared else "documents__search")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
            peer = pool.submit(rpc, "peer", "operations__add")
            if expected_bypass:
                fast_elapsed = peer.result(timeout=1.4)
                assert Fast.work == ["peer"] and not holder.done() and not queued.done()
                assert metrics(port)["mcpguard_proxy_queued_requests"] == 1
            else:
                wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 2)
                assert Fast.work == [] and not peer.done()
        finally:
            Slow.release.set()
        holder.result(timeout=3)
        queued.result(timeout=3)
        peer_elapsed = peer.result(timeout=3)
        assert Fast.work == ["peer"] and Slow.work == (["holder"] if shared else ["holder", "older"])
        bypassed = metrics(port).get("mcpguard_proxy_queue_bypassed_total", 0)
        assert bypassed == int(expected_bypass)
    return {"policy": mode, "older_uses_both_routes": shared, "global_active_limit": global_limit,
            "queue_limit": queue_limit,
            "peer_completed_before_release": expected_bypass, "peer_ms": fast_elapsed if expected_bypass else peer_elapsed,
            "queue_bypasses": bypassed}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--fifo-only", action="store_true")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    results = [case(binary, "fifo", False, 2)]
    if not args.fifo_only:
        results.extend(case(binary, "disjoint", shared, limit) for shared, limit in ((False, 2), (True, 2), (False, 1)))
        results.append(case(binary, "disjoint", False, 2, queue_limit=1))
    report = {"gateway_sha256": digest(binary), "cases": results}
    if args.output:
        args.output.mkdir()
        path = args.output / "report.json"
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (args.output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary),
            "source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
            "sha256": {"report.json": digest(path)}}, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
