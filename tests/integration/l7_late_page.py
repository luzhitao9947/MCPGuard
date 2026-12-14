"""Return a valid continuation after client close but before cancellation cleanup."""
import argparse
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
import socket
import tempfile
from threading import Event

from l2_catalog_branches import catalog, checked_catalog, drained, launch_env, open_catalog
from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from s2_principals import write
from s5_catalog_epoch import tool
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest
from u3_approval_worker import preload
from u3_registry import entry, publish
from u9_telemetry_backoff import metrics


class Pages(DocumentsHandler):
    arrived, respond = Event(), Event()
    visits = []

    def dispatch(self, rpc):
        cursor = rpc["params"].get("cursor")
        self.visits.append(cursor)
        if cursor is None:
            self.arrived.set()
            assert self.respond.wait(3)
            result = {"tools": [tool("search")], "nextCursor": "last"}
        else:
            assert cursor == "last"
            result = {"tools": [tool("history")]}
        self.reply(rpc["id"], result=result)


def exercise(binary, gate, root, baseline, policy):
    with documents_server(Pages) as peer:
        binding = entry("reader", peer, catalog_cache_ms=1000)
        del binding["tool"]
        binding["tools"] = ["search", "history"]
        routes = root / "routes.json"
        publish(routes, binding)
        env = {**launch_env(routes), "MCPGUARD_QUEUE_POLICY": policy, "MCPGUARD_CATALOG_PAGES": "2",
               "LD_PRELOAD": preload(str(binary), str(gate))}
        with gateway_process(str(binary), env=env) as port:
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as client:
                    open_catalog(client, "closing")
                    assert Pages.arrived.wait(2)
                    client.sock.shutdown(socket.SHUT_RDWR)
                held = wait(lambda: m if (m := metrics(port))["mcpguard_proxy_cancelled_total"] == 1 else None)
                assert held["mcpguard_proxy_request_contexts"] == held["mcpguard_upstream_requests"] == 1
            finally:
                Pages.respond.set()
            returned = wait(lambda: m if not (m := metrics(port))["mcpguard_upstream_requests"] else None)
            assert returned["mcpguard_proxy_request_contexts"] == 1
            end = wait(lambda: m if not (m := metrics(port))["mcpguard_proxy_request_contexts"] else None)
            assert end["mcpguard_upstream_requests"] == 0
            if policy == "branch-refresh":
                assert end['mcpguard_upstream_slots{server="reader"}'] == 0
            late = list(Pages.visits)
            assert late == ([None, "last"] if baseline else [None]), late
            checked_catalog(catalog(port, "recovered"), ["reader__search", "reader__history"])
            assert Pages.visits[len(late):] == [None, "last"]
            assert drained(port)["mcpguard_proxy_cancelled_total"] == 1
            return {"visits_before_recovery": late, "visits_recovery": Pages.visits[len(late):],
                    "detached_tasks_before_release": held["mcpguard_upstream_requests"],
                    "contexts_after_late_response": returned["mcpguard_proxy_request_contexts"],
                    "contexts_after_cleanup": end["mcpguard_proxy_request_contexts"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("gate", type=Path)
    cli.add_argument("--baseline", action="store_true")
    cli.add_argument("--policy", choices=("branch-refresh", "disjoint"), default="branch-refresh")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary, gate = args.gateway.resolve(strict=True), args.gate.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="late-page-") as tmp:
        out = args.output or Path(tmp) / "results"
        out.mkdir()
        report = exercise(binary, gate, Path(tmp), args.baseline, args.policy)
        write(out / "report.json", report)
        write(out / "manifest.json", {"gateway_sha256": digest(binary), "gate_sha256": digest(gate),
              "gate_source_sha256": digest(Path(__file__).with_name("l7_page_gate.c")),
              "runner_sha256": digest(Path(__file__)), "baseline": args.baseline, "policy": args.policy,
              "sha256": {"report.json": digest(out / "report.json")}})
        print(report)
