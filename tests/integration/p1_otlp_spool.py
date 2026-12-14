"""Verify persistent OTLP batches against a real local HTTP collector."""
import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import tempfile
from threading import Event
import time

from h2_telemetry_retention import Peer, wait
from m1 import documents_server
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message
from tools.v2_stream_experiment import digest

PREFIX = "mcpguard_telemetry_"
LIMIT = 12


class Receiver(Collector):
    def do_POST(self):
        envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        spans = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"]
        mode = self.server.mode
        if mode == "partial":
            self.server.mode = "accept"
        self.server.arrivals.append({"mode": mode, "at": time.monotonic_ns(), "spans": spans})
        if mode == "hold":
            self.server.release_reply.wait(5)
            return
        payload = b'{"partialSuccess":{"rejectedSpans":"1"}}' if mode == "partial" else b"{}"
        self.send_response(503 if mode == "reject" else 200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@contextmanager
def gateway(binary, upstream, receiver, db, *, ttl=3600):
    env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_SPOOL": str(db),
           "MCPGUARD_OTLP_SPOOL_ROWS": str(LIMIT), "MCPGUARD_OTLP_SPOOL_TTL_S": str(ttl)}
    with subprocess.Popen([str(binary), "0", str(upstream)], env=env, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 20)[0], "Gateway startup timed out"
            ready = re.fullmatch(r"MCPGuard listening on 127\.0\.0\.1:(\d+)\n", proc.stdout.readline())
            assert ready
            yield int(ready[1]), proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            assert proc.wait(timeout=8) in (0, -9)


def call(port, query="fixture-private-display", expected=200):
    request = message("tools/call", "sample", name="documents__search", arguments={"query": query})
    status, reply = exchange(port, request, {"Authorization": "Bearer " + TOKEN})
    assert (status, reply["id"]) == (expected, "sample")


def rows(db):
    with sqlite3.connect(db, timeout=2) as sql:
        return sql.execute("SELECT id,state,important,confirmed,payload FROM batches ORDER BY id").fetchall()


def verify(binary, root):
    db = root / "spool.sqlite"
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server(Peer))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.arrivals, receiver.mode, receiver.release_reply = [], "reject", Event()
        start_collector(receiver, stack)
        with gateway(binary, upstream, receiver, db) as (port, proc):
            deadline = time.monotonic() + 8
            while metrics(port)[PREFIX + "export_failure_total"] < 6:
                assert time.monotonic() < deadline
                call(port)
                time.sleep(0.03)
            for _ in range(20):
                call(port)
            for _ in range(4):
                call(port, "fixture-busy", 503)
            filled = wait(lambda: (m if (m := metrics(port))[PREFIX + "spool_pending"] == LIMIT and
                                    m[PREFIX + "spool_dropped_spans_total"] and
                                    sum(row[1:3] == (0, 1) for row in rows(db)) == 4 else None))
            proc.kill()
            assert proc.wait(timeout=5) == -9

        backlog = rows(db)
        assert len(backlog) == LIMIT and sum(row[2] for row in backlog) == 4
        assert all(row[1] == 0 and row[3] is None for row in backlog)
        assert all(len({span["traceId"] for span in json.loads(row[4])}) == 1 for row in backlog)
        # A valid, previously committed row becomes malformed while the gateway is stopped.
        corrupt = next(row[0] for row in backlog if not row[2])
        with sqlite3.connect(db) as sql:
            sql.execute("UPDATE batches SET payload=? WHERE id=?", (b"[]", corrupt))

        receiver.mode = "hold"
        with gateway(binary, upstream, receiver, db) as (_, proc):
            held = wait(lambda: next((item for item in receiver.arrivals if item["mode"] == "hold"), None))
            attempted, = [row for row in rows(db) if row[1] == 1]
            assert attempted[2] and json.loads(attempted[4]) == held["spans"]
            proc.kill()
            assert proc.wait(timeout=5) == -9
        receiver.release_reply.set()

        receiver.mode = "partial"
        with gateway(binary, upstream, receiver, db) as (port, _):
            drained = wait(lambda: (m if (m := metrics(port))[PREFIX + "spool_corrupt_batches_total"] == 1 and
                                    not m[PREFIX + "spool_pending"] else None), seconds=10)
            assert drained[PREFIX + "spool_unknown_batches_total"] == 1
            assert drained[PREFIX + "spool_partial_batches_total"] == 1
            assert drained[PREFIX + "spool_errors_total"] == 0
        outcomes = {row[0]: row for row in rows(db)}
        assert outcomes[corrupt][1] == 5 and outcomes[attempted[0]][1:4] == (4, 1, None)
        partial, = [row for row in outcomes.values() if row[1] == 3]
        assert partial[3] == len(json.loads(partial[4])) - 1
        checked = [span for item in receiver.arrivals for span in item["spans"]]
        identities = Counter((span["traceId"], span["spanId"]) for span in checked)
        assert max(identities.values()) == 1
        assert all("attributes" not in span for span in checked)
        ages = [item["at"] for item in receiver.arrivals if item["mode"] in ("partial", "accept")]
        assert len(ages) == LIMIT - 2 and min(b - a for a, b in zip(ages, ages[1:])) >= 17_000_000
        assert db.stat().st_size <= 2 * 1024 * 1024

        expiry_db = root / "expiring.sqlite"
        receiver.mode = "reject"
        with gateway(binary, upstream, receiver, expiry_db, ttl=2) as (port, proc):
            call(port)
            wait(lambda: metrics(port)[PREFIX + "export_failure_total"])
            call(port)
            wait(lambda: metrics(port)[PREFIX + "spool_pending"])
            proc.kill()
            assert proc.wait(timeout=5) == -9
        time.sleep(2.1)
        receiver.mode = "accept"
        with gateway(binary, upstream, receiver, expiry_db, ttl=2) as (port, _):
            expired = wait(lambda: metrics(port)[PREFIX + "spool_expired_batches_total"])
            assert expired == 1
            assert all(not row[4] for row in rows(expiry_db))
            call(port)
            wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"])
            assert metrics(port)[PREFIX + "spool_payload_bytes"] > 0
            wait(lambda: metrics(port)[PREFIX + "spool_payload_bytes"] == 0, seconds=5)
            assert all(not row[4] for row in rows(expiry_db))
    return {"retained_groups": len(backlog), "prioritized_groups": sum(row[2] for row in backlog),
            "dropped_spans": filled[PREFIX + "spool_dropped_spans_total"], "expired_groups": expired,
            "confirmed_replay_batches": len(ages) - 1, "collector_arrivals": receiver.arrivals,
            "unknown_states": sum(row[1] == 4 for row in outcomes.values()),
            "partial_confirmed_spans": partial[3], "database_bytes": db.stat().st_size, "idle_payload_pruned": True,
            "replay_min_interval_ms": min(b - a for a, b in zip(ages, ages[1:])) / 1e6}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mcpguard-p1-") as tmp:
        binary = args.gateway.resolve(strict=True)
        report = verify(binary, Path(tmp))
    report["gateway_sha256"] = digest(binary)
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
    print({key: value for key, value in report.items() if key != "collector_arrivals"})
