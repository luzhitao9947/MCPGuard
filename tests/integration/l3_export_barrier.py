"""Pair immediate and held OTLP responses while the business reactor serves identical offers."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import write
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector


class BarrierCollector(Collector):
    def do_POST(self):
        size = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(size))
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        row = {"arrived_ns": monotonic_ns(), "body_bytes": size, "spans": spans}
        self.server.records.append(row)
        if not self.server.first.is_set():
            self.server.first.set()
            if self.server.hold:
                row["released_by_test"] = self.server.release.wait(.44)
        row["reply_started_ns"] = monotonic_ns()
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def at(origin, offset_ms):
    sleep(max(0, (origin + offset_ms * 1_000_000 - monotonic_ns()) / 1e9))


def run(binary, output, native, upstream, identities, hold):
    output.mkdir()
    database = native / (output.name + ".sqlite")
    requests = []
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), BarrierCollector, bind_and_activate=False))
        receiver.server_bind()
        receiver.records, receiver.hold, receiver.first, receiver.release = [], hold, Event(), Event()
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_SPOOL": str(database),
               "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "1", "MCPGUARD_OTLP_SPOOL_ROWS": "16",
               "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256"}
        with gateway_process(str(binary), upstream, env=env) as port:
            def call(identity):
                rpc = message("tools/call", identity, name="documents__search", arguments={"query": "闸门"})
                start = monotonic_ns()
                status, body = exchange(port, rpc, {"Authorization": "Bearer " + TOKEN,
                                                   "traceparent": f"00-{identity}-1234567890abcdef-01"})
                end = monotonic_ns()
                assert status == 200 and body["id"] == identity
                assert body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
                requests.append({"id": identity, "status": status, "start_ns": start, "end_ns": end})

            call(identities[0])
            assert receiver.first.wait(2)
            origin = receiver.records[0]["arrived_ns"]
            try:
                for index, identity in enumerate(identities[1:], 1):
                    at(origin, index * 10)
                    call(identity)
                at(origin, 180)
                sampled = monotonic_ns()
                mid = metrics(port)
                with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.05)) as reader:
                    stored = reader.execute("SELECT state,spans FROM batches ORDER BY id").fetchall()
                sampled_end = monotonic_ns()
                at(origin, 300)
            finally:
                released = monotonic_ns()
                receiver.release.set()

            def drained():
                current = metrics(port)
                pending = ("mcpguard_telemetry_queue_depth", PREFIX + "staging_spans", PREFIX + "pending",
                           "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests", "mcpguard_upstream_requests")
                if current["mcpguard_telemetry_export_spans_delivered_total"] == 4 * len(identities) and not any(current[key] for key in pending):
                    return current

            final = wait(drained)

    accounting = reconcile(final)
    attempts = receiver.records
    write(output / "observed.json", {"requests": requests, "collector": attempts, "before_release": mid,
        "sample_ns": sampled, "sample_end_ns": sampled_end, "release_ns": released, "ledger_at_sample": stored,
        "drained_metrics": final, "accounting": accounting})
    spans = [span for attempt in attempts for span in attempt["spans"]]
    assert len(spans) == len({(span["traceId"], span["spanId"]) for span in spans}) == 4 * len(identities)
    assert [row["spans"][-1]["traceId"] for row in attempts] == identities
    assert len(attempts) == len(identities) and all(len(attempt["spans"]) == 4 for attempt in attempts)
    assert final[PREFIX + "export_body_bytes_total"] == sum(row["body_bytes"] for row in attempts)
    assert accounting["generated"] == accounting["producer_accepted"] == accounting["buffered"] == len(spans)
    assert final["mcpguard_telemetry_export_failure_total"] == 0 and not sum(accounting["loss_spans_by_reason"].values())
    assert requests[-1]["end_ns"] < sampled <= sampled_end <= released
    if hold:
        assert attempts[0]["released_by_test"] and attempts[0]["reply_started_ns"] >= released
    else:
        assert attempts[0]["reply_started_ns"] < sampled
    return {"business_completions_before_sample": len(requests), "sample_offset_ns": sampled - origin,
            "first_reply_delay_ns": attempts[0]["reply_started_ns"] - origin,
            "producer_queue_at_sample": mid["mcpguard_telemetry_queue_depth"],
            "sqlite_rows_at_sample": len(stored), "claimed_only_at_sample": stored == [(1, 4)],
            "requests_still_active_at_sample": mid["mcpguard_proxy_active_requests"],
            "cumulative_producer_wait_ns": final[PREFIX + "producer_wait_ns_total"],
            "mean_producer_wait_ms_per_span": final[PREFIX + "producer_wait_ns_total"] / len(spans) / 1e6,
            "cumulative_export_ns": final[PREFIX + "export_ns_total"],
            "confirmed_spans": len(spans), "wire_bytes": final[PREFIX + "export_body_bytes_total"], "lost_spans": 0}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--expected-sha256", required=True)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    assert digest(binary) == args.expected_sha256
    args.output.mkdir()
    identities = [uuid4().hex for _ in range(13)]
    write(args.output / "plan.json", {"identities": identities, "offer_step_ms": 10, "sample_ms": 180, "release_ms": 300})
    with tempfile.TemporaryDirectory(prefix="l3-export-gate-") as tmp, documents_server() as upstream:
        healthy = run(binary, args.output / "healthy", Path(tmp), upstream, identities, False)
        held = run(binary, args.output / "held", Path(tmp), upstream, identities, True)
    observed = (healthy["producer_queue_at_sample"] == 0 and healthy["sqlite_rows_at_sample"] > 1 and
                held["producer_queue_at_sample"] == 48 and held["claimed_only_at_sample"] and
                not held["requests_still_active_at_sample"] and not healthy["requests_still_active_at_sample"])
    report = {"gate_effect_observed": observed, "healthy": healthy, "held": held}
    write(args.output / "report.json", report)
    write(args.output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.relative_to(args.output).as_posix(): digest(item)
        for item in args.output.rglob("*") if item.is_file()}})
    print(json.dumps(report))
