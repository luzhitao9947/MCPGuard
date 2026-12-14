"""Verify grouped SQLite ingestion and measure the effect of a real writer lock."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from h2_telemetry_retention import Receiver, wait
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import exchange, message
from tools.spool_accounting import reconcile
from tools.v2_stream_experiment import digest

PREFIX = "mcpguard_telemetry_spool_"


class HeldCollector(Receiver):
    def do_POST(self):
        if not self.server.entered.is_set():
            self.server.entered.set()
            assert self.server.release.wait(3)
        envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        spans = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"]
        partial = self.server.partial and len(spans) > 4
        if partial:
            self.server.partial = False
        self.server.batches.append({"spans": spans, "partial": partial})
        body = b'{"partialSuccess":{"rejectedSpans":"1"}}' if partial else b"{}"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run(binary, root, wire):
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-s1-ingest-")))
        file = directory / "spool.sqlite"
        docs = stack.enter_context(documents_server())
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), HeldCollector, bind_and_activate=False))
        collector.server_bind()
        collector.batches, collector.partial = [], wire
        collector.entered, collector.release = Event(), Event()
        start_collector(collector, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_TRACE_LOG": str(root / "gateway.jsonl"),
               "MCPGUARD_OTLP_SPOOL": str(file), "MCPGUARD_OTLP_PORT": str(collector.server_port),
               "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "8" if wire else "1"}
        gateway = stack.enter_context(gateway_process(str(binary), docs, env=env))

        def schema_ready():
            if not file.exists():
                return False
            with sqlite3.connect(file, timeout=2) as connection:
                return connection.execute("PRAGMA user_version").fetchone()[0] == 4

        wait(schema_ready)

        def call(identity):
            trace = uuid4().hex
            status, response = exchange(gateway, message("tools/call", identity,
                name="documents__search", arguments={"query": "闸门"}),
                {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{trace}-1234567890abcdef-01"})
            assert status == 200 and response["id"] == identity
            return trace

        with sqlite3.connect(file, timeout=2) as lock:
            lock.execute("BEGIN IMMEDIATE")
            blocked = call("sqlite-lock")
            wait(lambda: metrics(gateway)[PREFIX + 'loss_spans_total{reason="spool_transaction_failure"}'] == 4)
            lock.rollback()
        first = call("collector-gate")
        assert collector.entered.wait(3)
        try:
            with ThreadPoolExecutor(max_workers=8) as requests:
                observed = [first, *requests.map(call, [f"burst-{i}" for i in range(8)])]
        finally:
            collector.release.set()
        counts = wait(lambda: (m if (m := metrics(gateway))["mcpguard_telemetry_export_spans_delivered_total"] == 36 - wire
                               and m[PREFIX + "pending"] == 0 else None))
        with sqlite3.connect(file, timeout=2) as db:
            ledger = db.execute("SELECT id, state, groups, spans, confirmed FROM deliveries ORDER BY id").fetchall()
            members = db.execute("SELECT id, wire_id, state, spans, confirmed FROM batches ORDER BY id").fetchall()
    account = reconcile(counts)
    assert account["buffered"] == 36 and account["pre_buffer_worker_losses"] == 4
    assert counts[PREFIX + "store_transactions_total"] < 9
    receipts = [span for batch in collector.batches for span in batch["spans"]]
    assert {span["traceId"] for span in receipts} == set(observed) and blocked not in observed
    assert len({(span["traceId"], span["spanId"]) for span in receipts}) == len(receipts) == 36
    if wire:
        (identity, _, groups, spans, confirmed), = [row for row in ledger if row[1] == 3]
        assert groups >= 2 and confirmed == spans - 1
        partial_members = [row for row in members if row[1] == identity]
        assert len(partial_members) == groups and sum(row[3] for row in partial_members) == spans
        assert all(row[2] == 3 and row[4] is None for row in partial_members)
        assert len(collector.batches) < 9
    else:
        assert all(row[1] == 2 and row[2] == 1 and row[3] == row[4] for row in ledger)
    report = {"gateway_sha256": digest(binary), "accounting": account,
              "store_transactions": counts[PREFIX + "store_transactions_total"],
              "store_us": counts[PREFIX + "store_us_total"], "http_deliveries": len(collector.batches),
              "wire_partial": wire, "ledger": ledger, "members": members}
    for name, data in (("collector.json", collector.batches), ("metrics.json", counts), ("report.json", report)):
        (root / name).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps({"runner_sha256": digest(Path(__file__)),
        "gateway_sha256": digest(binary), "sha256": {path.name: digest(path) for path in root.iterdir()}}, indent=2) + "\n",
        encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--wire", action="store_true")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s1-ingest-proof-") as tmp:
        root = args.output or Path(tmp) / "results"
        root.mkdir()
        run(args.gateway.resolve(strict=True), root, args.wire)
