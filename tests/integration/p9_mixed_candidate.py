"""Run a bounded 2.2 integration window across the new request and telemetry paths."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import secrets
import signal
import sqlite3
import tempfile
import time
from uuid import uuid4

from h2_telemetry_retention import Receiver, wait
from h5_https import certificate, tls_fixture
from m1 import documents_server, gateway_process
from m4 import env_for
from p3_mrtr_registry import Left, Right, SECOND
from p4_catalog_budget import Primary
from p7_subscriptions import acknowledged, changed, listen
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_snapshot import write_version
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import exchange, message
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash, write_csv

PREFIX = "mcpguard_telemetry_"


class SecureRight(Right):
    def read_mcp_request(self):
        assert self.headers.get_all("Authorization") == ["Bearer " + self.scope]
        del self.headers["Authorization"]
        return super().read_mcp_request()


def save(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        file.write("\n")


def run(binary, root, seconds, subscribers, spool_ttl):
    root.mkdir()
    routes, next_routes, policy, settings = (root / name for name in ("routes.json", "next.json", "policy.json", "mrtr.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    save(settings, {"pending": 8, "tools": [{"tool": name + "__search", "pending": 4, "per_client": 2}
                                            for name in ("left", "secure")]})
    Primary.tools = [f"tool-{index:02d}" for index in range(16)]
    SecureRight.scope = secrets.token_urlsafe(32)
    principals = (TOKEN, SECOND, secrets.token_urlsafe(32), secrets.token_urlsafe(32))
    samples, resources = [], []
    with ExitStack() as stack:
        native = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-p9-")))
        approvals, state, spool = (native / name for name in ("pins.sqlite", "routes.sqlite", "spool.sqlite"))
        ca = certificate(native, "ca")
        cert = certificate(native, "peer", "IP:127.0.0.1", ca)
        left = stack.enter_context(documents_server(Left))
        secure = stack.enter_context(tls_fixture(cert, handler=SecureRight))
        index = stack.enter_context(documents_server(Primary))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches = True, []
        start_collector(receiver, stack)
        bindings = (entry("left", left), entry("secure", secure, https=True, auth_env="MCPGUARD_UPSTREAM_TOKEN_P9"),
                    {"id": "index", "port": index, "protocol": "2026-07-28", "tools": Primary.tools, "tool_budget": 16})
        write_version(routes, "A", *bindings)
        write_version(next_routes, "B", *bindings)
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_CLIENT_TOKEN_SHA256": ",".join(sha256(token.encode()).hexdigest() for token in principals[1:]),
               "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_ROUTE_RELOAD": str(next_routes),
               "MCPGUARD_ROUTE_STATE": str(state), "MCPGUARD_BASELINES": str(approvals),
               "MCPGUARD_CATALOG_PAGES": "4", "MCPGUARD_MRTR_CONFIG": str(settings),
               "MCPGUARD_UPSTREAM_CA": str(ca[0]), "MCPGUARD_UPSTREAM_TOKEN_P9": SecureRight.scope,
               "MCPGUARD_SUBSCRIPTIONS": "on", "MCPGUARD_SUBSCRIPTION_SECONDS": str(seconds + 15),
               "MCPGUARD_METRICS": "on", "MCPGUARD_OTLP_PORT": str(receiver.server_port),
               "MCPGUARD_OTLP_SPOOL": str(spool), "MCPGUARD_OTLP_SPOOL_TTL_S": str(spool_ttl)}
        port, pid = stack.enter_context(gateway_process(str(binary), env=env, include_pid=True))

        def request(method, token, identity, **params):
            return exchange(port, message(method, identity, **params), {"Authorization": "Bearer " + token})

        assert request("tools/list", TOKEN, "enroll")[0] == 200
        for name in ["left__search", "secure__search", *["index__" + item for item in Primary.tools]]:
            approval(str(binary), approvals, name, pins(approvals, "@registry/" + name, 0)[1])
        streams = []
        for i in range(subscribers):
            identity = f"p9-listener-{i}"
            stream = stack.enter_context(listen(port, identity, principals[i // 2]))
            if subscribers > 1 and i == subscribers - 1:
                assert stream.status == 200
            else:
                acknowledged(stream, identity)
                streams.append((identity, stream))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=4))

        def workflow(service, token):
            identity = uuid4().hex
            now = time.monotonic()
            fields = {"name": service + "__search", "arguments": {"query": "same"}}
            status, first = request("tools/call", token, identity, **fields)
            assert status == 200, first
            ticket = first["result"]["requestState"]
            status, final = request("tools/call", token, identity + "-resume", requestState=ticket, **fields)
            assert status == 200 and final["result"]["structuredContent"]["continued"] is True, final
            return {"request": identity, "kind": service, "http_status": status, "operations": 2,
                    "milliseconds": (time.monotonic() - now) * 1000}

        started = time.monotonic()
        published = restored = False
        receiver.available = False
        while time.monotonic() - started < seconds:
            now = time.monotonic()
            elapsed = now - started
            left_future = executor.submit(workflow, "left", TOKEN)
            right_future = executor.submit(workflow, "secure", SECOND)
            identity = uuid4().hex
            status, catalog = request("tools/list", TOKEN, identity)
            assert status == 200 and len(catalog["result"]["tools"]) == 18
            samples.append({"request": identity, "kind": "catalog", "http_status": status, "operations": 1,
                            "milliseconds": (time.monotonic() - now) * 1000})
            samples.extend((left_future.result(), right_future.result()))
            if not published and elapsed > seconds / 3:
                change(port, pid, signal.SIGHUP, "published")
                for subscription, stream in streams:
                    changed(stream, subscription)
                with closing(sqlite3.connect(approvals, timeout=0)) as lock:
                    lock.execute("BEGIN IMMEDIATE")
                    status, body = request("tools/call", TOKEN, "locked-pins", name="left__search", arguments={"query": "same"})
                    assert status == 403 and body["error"]["data"]["reason"] == "baseline_unavailable"
                    lock.rollback()
                published = True
            if not restored and elapsed > seconds / 2:
                receiver.available = True
                restored = True
            health = metrics(port)
            resources.append({"elapsed_s": elapsed, **resource_sample(pid),
                              "spool_pending": health[PREFIX + "spool_pending"],
                              "spool_dropped": health[PREFIX + "spool_dropped_spans_total"]})
            time.sleep(max(0, 0.25 - (time.monotonic() - now)))
        assert published and restored
        wait(lambda: metrics(port)[PREFIX + "spool_pending"] == 0, seconds=12)
        final = metrics(port)
        assert final[PREFIX + "export_failure_total"] > 0 and final[PREFIX + "export_spans_delivered_total"] > 0
        assert final[PREFIX + "spool_errors_total"] == 0
        allocated = spool.stat().st_size
    write_csv(root / "requests.csv", samples)
    write_csv(root / "resources.csv", resources)
    save(root / "collector.json", receiver.batches)
    ids = [(item["traceId"], item["spanId"]) for batch in receiver.batches if batch["accepted"] for item in batch["spans"]]
    assert len(ids) == len(set(ids))
    result = {"seconds": seconds, "workflow_records": len(samples), "business_http_requests": sum(row["operations"] for row in samples),
              "threads": sorted({row["threads"] for row in resources}), "rss_peak_kib": max(row["peak_rss_kib"] for row in resources),
              "fd_min": min(row["descriptors"] for row in resources), "fd_max": max(row["descriptors"] for row in resources),
              "database_bytes": allocated, "subscription_change_received": published, "subscriptions": subscribers,
              "read_notifications": len(streams), "spool_ttl_s": spool_ttl, "sqlite_lock_denied": True,
              "duplicates": len(ids) - len(set(ids)), "terminal_metrics": final}
    save(root / "report.json", result)
    save(root / "checkpoint.json", {"state": "complete", "requests": len(samples), "resources": len(resources)})
    save(root / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "platform": platform.platform(),
        "sha256": {path.name: digest(path) for path in sorted(root.iterdir()) if path.is_file()}})
    print({key: value for key, value in result.items() if key != "terminal_metrics"})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--seconds", type=int, default=60, choices=range(10, 106), metavar="10..105")
    cli.add_argument("--subscribers", type=int, choices=range(1, 9), default=1, metavar="1..8")
    cli.add_argument("--spool-ttl", type=int, choices=range(1, 86401), default=3600, metavar="1..86400")
    args = cli.parse_args()
    run(args.gateway.resolve(strict=True), args.output.resolve(), args.seconds, args.subscribers, args.spool_ttl)
