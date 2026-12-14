"""Compare the OTLP export barrier and verify shutdown, recovery and backoff."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from time import monotonic_ns
from unittest.mock import patch
from uuid import uuid4

import l3_export_barrier as barrier
from m1 import documents_server, gateway_process
from h2_telemetry_retention import wait
from m4 import env_for
from p1_otlp_spool import call
from s2_principals import write
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector


INFLIGHT = PREFIX + "inflight_groups"
DELIVERED = "mcpguard_telemetry_export_spans_delivered_total"


class ControlledReceiver(Collector):
    def do_POST(self):
        size = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(size))
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        action = self.server.actions[len(self.server.records)]
        row = {"arrived_ns": monotonic_ns(), "action": action, "body_bytes": size, "spans": spans}
        self.server.records.append(row)
        if action == "hold":
            self.server.entered.set()
            row["released_by_test"] = self.server.release.wait(10)
            self.server.departed.set()
            return
        content = b'{"partialSuccess":{"rejectedSpans":"1"}}' if action == "partial" else b"{}"
        self.send_response(503 if action == "reject" else 200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def receiver_fixture(stack, database, actions):
    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), ControlledReceiver, bind_and_activate=False))
    server.server_bind()
    server.actions, server.records = actions, []
    server.entered, server.release, server.departed = Event(), Event(), Event()
    start_collector(server, stack)
    env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_OTLP_PORT": str(server.server_port), "MCPGUARD_OTLP_SPOOL": str(database),
           "MCPGUARD_OTLP_SPOOL_EXPORT": "async", "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "1",
           "MCPGUARD_OTLP_SPOOL_ROWS": "16", "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64",
           "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256"}
    return server, env


def ledger(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        groups = db.execute("SELECT state,spans,confirmed FROM batches ORDER BY id").fetchall()
        wire = db.execute("SELECT state,groups,spans,confirmed FROM deliveries ORDER BY id").fetchall()
    return {"groups": groups, "wire": wire}


def drained(port, expected):
    snapshot = metrics(port)
    counters = (INFLIGHT, PREFIX + "pending", PREFIX + "staging_spans", "mcpguard_telemetry_queue_depth")
    if snapshot[DELIVERED] == expected and not any(snapshot[key] for key in counters):
        return snapshot


def check_wire(records, expected):
    spans = [(span["traceId"], span["spanId"]) for item in records for span in item["spans"]]
    assert len(spans) == len(set(spans)) == 4 * expected
    assert len(records) == expected and all(len(item["spans"]) == 4 for item in records)


def shutdown(binary, output, native, upstream):
    database = native / "stop.sqlite"
    with ExitStack() as stack:
        receiver, env = receiver_fixture(stack, database, ["hold", "confirm", "confirm"])
        try:
            with gateway_process(str(binary), upstream, env=env) as port:
                call(port)
                assert receiver.entered.wait(2)
                for _ in range(2):
                    call(port)
                before = wait(lambda: s if (s := metrics(port))[PREFIX + "pending"] == 3 else None, seconds=.35)
                assert before[INFLIGHT] == 1 and len(receiver.records) == 1
                # The gateway_process context sends SIGTERM on exit and requires exit status 0.
                started = monotonic_ns()
            elapsed = monotonic_ns() - started
            stopped = ledger(database)
            write(output / "shutdown-ledger.json", stopped)
            assert stopped["groups"] == [(4, 4, None), (0, 4, None), (0, 4, None)], stopped
            assert stopped["wire"] == [(4, 1, 4, None)]
        finally:
            receiver.release.set()
        assert receiver.departed.wait(2) and receiver.records[0]["released_by_test"]
        with gateway_process(str(binary), upstream, env=env) as port:
            recovered = wait(lambda: drained(port, 8))
            assert recovered[PREFIX + "replayed_groups_total"] == 2
            assert recovered[PREFIX + "replayed_spans_total"] == 8
            assert recovered[PREFIX + "generated_spans_total"] == 0
        check_wire(receiver.records, 3)
        final = ledger(database)
        assert final["groups"] == [(4, 4, None), (2, 4, 4), (2, 4, 4)]
        write(output / "shutdown.json", {"before_sigterm": before, "sigterm_to_exit_ns": elapsed,
              "recovered_metrics": recovered, "recovered_ledger": final, "records": receiver.records})
    return {"exit_ns": elapsed, "unknown_groups": 1, "replayed_groups": 2, "duplicate_spans": 0}


def backoff(binary, output, native, upstream):
    database = native / "refused.sqlite"
    with ExitStack() as stack:
        receiver, env = receiver_fixture(stack, database, ["reject", "reject", "partial", "confirm"])
        with gateway_process(str(binary), upstream, env=env) as port:
            for _ in range(4):
                call(port)
            end = wait(lambda: drained(port, 7))
        check_wire(receiver.records, 4)
        times = [item["arrived_ns"] for item in receiver.records]
        delays = [second - first for first, second in zip(times, times[1:])]
        final = ledger(database)
        write(output / "backoff.json", {"metrics": end, "ledger": final, "retry_gaps_ns": delays,
              "records": receiver.records, "accounting": reconcile(end)})
        assert delays[0] >= 95_000_000 and delays[1] >= 190_000_000, delays
        assert final["wire"] == [(4, 1, 4, None), (4, 1, 4, None), (3, 1, 4, 3), (2, 1, 4, 4)]
        assert end[PREFIX + "unknown_batches_total"] == 2 and end[PREFIX + "partial_batches_total"] == 1
        assert end[PREFIX + "export_body_bytes_total"] == sum(item["body_bytes"] for item in receiver.records)
        assert end["mcpguard_telemetry_failed_batch_spans_total"] == 9
    return {"gaps_ns": delays, "confirmed_spans": end[DELIVERED], "unknown_groups": 2, "partial_groups": 1,
            "duplicate_spans": 0}


def verify(binary, output, native):
    identities = [uuid4().hex for _ in range(13)]
    write(output / "plan.json", {"identities": identities, "sample_ms": 180, "release_ms": 300})
    with documents_server() as upstream:
        sync = barrier.run(binary, output / "sync", native, upstream, identities, True)
        # Reuse the frozen barrier without editing its environment defaults or changing the gateway binary.
        def async_environment(*args):
            return {**env_for(*args), "MCPGUARD_OTLP_SPOOL_EXPORT": "async"}

        with patch.object(barrier, "env_for", async_environment):
            asynchronous = barrier.run(binary, output / "async", native, upstream, identities, True)
        observation = json.loads((output / "async/observed.json").read_text())
        sample = observation["before_release"]
        assert sample[INFLIGHT] == 1 and sample[PREFIX + "pending"] == 13
        assert observation["ledger_at_sample"] == [[1, 4]] + [[0, 4]] * 12
        assert observation["drained_metrics"][INFLIGHT] == 0
        assert sync["wire_bytes"] == asynchronous["wire_bytes"]
        met = sync["producer_queue_at_sample"] == 48 and sync["claimed_only_at_sample"] and (
            asynchronous["producer_queue_at_sample"] == 0 and asynchronous["sqlite_rows_at_sample"] == 13)
        result = {"barrier_criterion_met": met, "sync": sync, "async": asynchronous,
                  "shutdown": shutdown(binary, output, native, upstream), "backoff": backoff(binary, output, native, upstream)}
    write(output / "report.json", result)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "barrier_sha256": digest(Path(barrier.__file__)),
        "sha256": {item.relative_to(output).as_posix(): digest(item) for item in output.rglob("*") if item.is_file()}})
    print(json.dumps(result))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l3-async-export-") as tmp:
        root = Path(tmp)
        directory = args.output or root / "results"
        directory.mkdir()
        verify(args.gateway.resolve(strict=True), directory, root)
