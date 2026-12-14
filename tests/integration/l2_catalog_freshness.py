"""Check whether a completed branch's cache lifetime ages while another route is held."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from threading import Event
from time import monotonic_ns, sleep

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION
from h2_telemetry_retention import wait
from l2_catalog_branches import catalog, checked_catalog, drained, launch_env
from s2_principals import write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest
from u3_registry import entry, publish
from u9_telemetry_backoff import metrics


FAST_TTL_MS = 350


def page(name, lifetime):
    return {"tools": [{"name": name, "inputSchema": {"type": "object"}}],
            "ttlMs": lifetime, "cacheScope": "public"}


class Fast(DocumentsHandler):
    def dispatch(self, request):
        assert request["method"] == "tools/list"
        cursor = request["params"].get("cursor")
        self.visits.append(cursor)
        if cursor is None:
            result = page("search", FAST_TTL_MS)
            if self.paginated:
                result["nextCursor"] = "next"
        else:
            assert self.paginated and cursor == "next"
            result = page("history", 3000)
        self.reply(request["id"], result=result)


class Held(DocumentsHandler):
    def dispatch(self, request):
        assert request["method"] == "tools/list"
        self.entered.set()
        assert self.release.wait(5)
        self.reply(request["id"], result=page("search", 3000))


def trial(binary, root, paginated, policy):
    routes = root / "routes.json"
    Fast.paginated, Fast.visits = paginated, []
    expected = ["fast__search", "fast__history", "held__search"] if paginated else ["fast__search", "held__search"]
    results = []
    with documents_server(Fast) as fast, documents_server(Held) as held:
        publish(routes, {"id": "fast", "protocol": VERSION, "port": fast, "catalog_cache_ms": 2000,
                         "tools": ["search", "history"] if paginated else ["search"]}, entry("held", held))
        env = {**launch_env(routes), "MCPGUARD_QUEUE_POLICY": policy, "MCPGUARD_CATALOG_PAGES": "2"}
        with gateway_process(str(binary), env=env) as port, ThreadPoolExecutor(1) as pool:
            for name, delay_ms in (("warm-control", 25), ("cache-hit", 420), ("cold-after-expiry", 420)):
                Held.entered, Held.release = Event(), Event()
                old_visits = len(Fast.visits)
                pending = pool.submit(catalog, port, name)
                try:
                    assert Held.entered.wait(2)
                    pages = 0 if name == "cache-hit" else 1 + int(paginated)
                    wait(lambda: len(Fast.visits) - old_visits == pages and
                         metrics(port)["mcpguard_upstream_requests"] == 1, seconds=1)
                    started = monotonic_ns()
                    seen = len(Fast.visits) - old_visits
                    assert seen == pages, (name, seen)
                    sleep(delay_ms / 1000)
                    assert not pending.done()
                finally:
                    released = monotonic_ns()
                    Held.release.set()
                reply = pending.result(timeout=3)
                checked_catalog(reply, expected)
                assert reply[1]["id"] == name
                result = reply[1]["result"]
                results.append({"case": name, "upstream_pages": seen, "verified_wait_ns": released - started,
                                "ttl_ms": result["ttlMs"], "cache_scope": result["cacheScope"]})
            state = drained(port)
            assert state["mcpguard_catalog_cache_hits_total"] == 1
    return results


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--policy", choices=("branch-refresh", "disjoint"), default="branch-refresh")
    cli.add_argument("--baseline", action="store_true", help="confirm stale positive TTL on the previous binary")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="l2-freshness-") as scratch:
        root = Path(scratch)
        output = args.output or root / "proof"
        output.mkdir()
        rows = {"single_page": trial(binary, root, False, args.policy), "two_pages": trial(binary, root, True, args.policy)}
        write(output / "report.json", rows)
        for control, cached, cold in rows.values():
            assert 0 < control["ttl_ms"] <= FAST_TTL_MS, control
            for record in (cached, cold):
                assert record["verified_wait_ns"] >= FAST_TTL_MS * 1_000_000
                assert (record["ttl_ms"] > 0 if args.baseline else record["ttl_ms"] == 0), record
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
              "baseline": args.baseline, "policy": args.policy, "first_page_ttl_ms": FAST_TTL_MS,
              "sha256": {"report.json": digest(output / "report.json")}})
        print(json.dumps(rows))
