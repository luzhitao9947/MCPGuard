"""Trigger real SQLite FULL and distinguish it from the logical payload limit."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from uuid import uuid4

from h2_telemetry_retention import Receiver, wait
from m1 import documents_server, gateway_process
from m4 import env_for
from s1_spool_groups import Catalog
from u3_registry import TOKEN, publish
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import VERSION, exchange, message
from tools.spool_accounting import reconcile
from tools.v2_stream_experiment import digest, tree_hash

PREFIX = "mcpguard_telemetry_spool_"


def run(binary, directory, physical):
    directory.mkdir()
    routes = directory / "routes.json"
    trace = directory / "gateway.jsonl"
    with ExitStack() as stack:
        native = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-capacity-")))
        spool = native / "spool.sqlite"
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches = False, []
        start_collector(collector, stack)
        peers = [stack.enter_context(documents_server(Catalog)) for _ in range(4)]
        publish(routes, *[{"id": f"catalog-{index}", "port": port, "protocol": VERSION,
            "tools": [f"page-{page}" for page in range(8)]} for index, port in enumerate(peers)])
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_CATALOG_PAGES": "8",
               "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_OTLP_PORT": str(collector.server_port),
               "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_OTLP_SPOOL": str(spool),
               "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "64" if physical else "2048",
               "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "512" if physical else "1"}
        with gateway_process(str(binary), env=env) as gateway:
            reason = PREFIX + ("disk_full_transactions_total" if physical else 'loss_spans_total{reason="spool_byte_limit"}')
            for index in range(26):
                identity = uuid4().hex
                status, result = exchange(gateway, message("tools/list", identity), {"Authorization": "Bearer " + TOKEN,
                    "traceparent": f"00-{identity}-1234567890abcdef-01"})
                assert status == 200 and len(result["result"]["tools"]) == 32
                if metrics(gateway)[reason]:
                    break
            snapshot = wait(lambda: m if (m := metrics(gateway))[reason] and
                m["mcpguard_telemetry_queue_depth"] == 0 and m[PREFIX + "staging_spans"] == 0 else None)
            assert snapshot[PREFIX + "database_peak_bytes"] <= (65536 if physical else 2 * 1024 * 1024)
            actual_bytes = spool.stat().st_size
        alert = reconcile(snapshot)
        if physical:
            assert snapshot[PREFIX + "journal_peak_bytes"] > 0
            assert alert["loss_spans_by_reason"]["spool_transaction_failure"] > 0
            # Give a real existing pending row a future timestamp in this private fixture.
            with sqlite3.connect(spool) as db:
                row, = db.execute("SELECT id FROM batches WHERE state=0 ORDER BY id LIMIT 1").fetchone()
                db.execute("UPDATE batches SET created=? WHERE id=?", (int(time.time()) + 3600, row))
            collector.available = True
            with gateway_process(str(binary), env=env) as gateway:
                try:
                    wait(lambda: metrics(gateway)[PREFIX + "expired_batches_total"] >= 1)
                finally:
                    (directory / "restart-metrics.json").write_text(json.dumps(metrics(gateway), indent=2),
                                                                     encoding="utf-8")
                with sqlite3.connect(spool) as db:
                    assert db.execute("SELECT state,length(payload) FROM batches WHERE id=?", (row,)).fetchone() == (6, 0)
        else:
            assert alert["buffered"] == 0 and alert["loss_spans_by_reason"]["spool_byte_limit"] > 0
            assert snapshot[PREFIX + "disk_full_transactions_total"] == 0
    (directory / "metrics.json").write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    return {"offered": index + 1, "database_bytes": actual_bytes, "snapshot": snapshot, "accounting": alert,
            "future_timestamp_expired": physical}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    args.output.mkdir()
    report = {mode: run(args.gateway.resolve(strict=True), args.output / mode, mode == "physical")
              for mode in ("physical", "logical")}
    (args.output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (args.output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(args.gateway),
        "source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
        "sha256": {p.relative_to(args.output).as_posix(): digest(p) for p in sorted(args.output.rglob("*")) if p.is_file()}},
        indent=2), encoding="utf-8")
    print(json.dumps({mode: {"rows_seen": value["offered"], "database_bytes": value["database_bytes"],
        "full_transactions": value["snapshot"][PREFIX + "disk_full_transactions_total"],
        "journal_peak_bytes": value["snapshot"][PREFIX + "journal_peak_bytes"],
        "losses": value["accounting"]["loss_spans_by_reason"]} for mode, value in report.items()}))
