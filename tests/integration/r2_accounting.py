"""Independent producer counts, POST receipts, crash recovery, and SQLite pressure."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
from threading import Event
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, wait
from l3_async_capacity import issue
from l3_async_export import receiver_fixture, ledger, drained
from m4 import env_for
from s1_spool_ingest import HeldCollector
from s2_principals import write
from tools.r2_accounting import close
from tools.spool_accounting import PREFIX
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


def score(output, label, snapshot):
    result = close(snapshot)
    write(output / (label + ".json"), {"metrics": snapshot, "account": result})
    for key in ("generated_critical_spans", "accepted_critical_spans", "assembled_critical_spans",
                "buffered_critical_spans", "claimed_critical_spans", "fully_confirmed_critical_spans"):
        bad = snapshot.copy()
        bad[PREFIX + key + "_total"] += 1
        try:
            close(bad)
        except ValueError:
            continue
        raise AssertionError(f"Accepted a changed count: {key}")
    return result


def pressure(binary, peer, root, output):
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), HeldCollector, bind_and_activate=False))
        receiver.server_bind()
        receiver.batches, receiver.partial = [], False
        receiver.entered, receiver.release = Event(), Event()
        start_collector(receiver, stack)
        audit = root / "pressure.jsonl"
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_OTLP_PORT": str(receiver.server_port),
               "MCPGUARD_OTLP_SPOOL": str(root / "queue.sqlite"), "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "8",
               "MCPGUARD_OTLP_SPOOL_ROWS": "128"}
        with gateway_process(str(binary), peer, env=env) as port:
            issue(port)
            assert receiver.entered.wait(2)
            try:
                for _ in range(80):
                    trace = uuid4().hex
                    status, _ = exchange(port, message("ping", trace), {"Authorization": "Bearer fixture-expired",
                                                   "traceparent": f"00-{trace}-1234567890abcdef-01"})
                    assert status == 401
                mid = metrics(port)
                assert mid["mcpguard_telemetry_queue_depth"] == 128
                assert mid[PREFIX + "generated_critical_spans_total"] == 160
            finally:
                receiver.release.set()
            end = wait(lambda: drained(port, 132))
    result = score(output, "queue", end)
    observed = [json.loads(line) for line in audit.read_text().splitlines()]
    assert len(observed) == 132 and sum(row["failed"] for row in observed) == 128
    assert result["critical_losses"]["producer_queue_full"] == 32 and result["critical_fraction"] == .8
    assert len({(s["traceId"], s["spanId"]) for b in receiver.batches for s in b["spans"]}) == 132
    write(output / "queue-barrier.json", mid)
    return result


def responses(binary, peer, root, output):
    database = root / "responses.sqlite"
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, database, ["partial", "reject", "confirm"])
        env["MCPGUARD_TRACE_LOG"] = str(root / "receipts.jsonl")
        with gateway_process(str(binary), peer, env=env) as port:
            traces = [issue(port, True) for _ in range(3)]
            snapshot = wait(lambda: drained(port, 7))
    posted = [r["spans"] for r in server.records]
    assert [b[-1]["traceId"] for b in posted] == traces
    counts = [sum(s["status"]["code"] == 2 for s in b) for b in posted]
    result = score(output, "responses", snapshot)
    assert result["critical_generated"] == sum(counts)
    assert result["partial"] == 4 and result["unknown"] == 4
    assert result["critical_confirmed_range"] == [counts[2] + max(0, counts[0]-1), counts[2] + min(3, counts[0])]
    assert result["critical_fraction"] is None
    write(output / "receipts.json", {"posts": server.records, "ledger": ledger(database)})
    return result


def restart(binary, peer, root, output):
    database = root / "restart.sqlite"
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, database, ["hold", "confirm"])
        try:
            with gateway_process(str(binary), peer, env=env, include_pid=True) as (port, pid):
                first = issue(port, True)
                assert server.entered.wait(2)
                second = issue(port, True)
                wait(lambda: metrics(port)[PREFIX + "pending"] == 2, seconds=.35)
                os.kill(pid, signal.SIGKILL)
        except RuntimeError as exc:
            if str(exc) != "Gateway exited with code -9":
                raise
        finally:
            server.release.set()
        before = ledger(database)
        assert [r[0] for r in before["groups"]] == [1, 0]
        with gateway_process(str(binary), peer, env=env) as port:
            end = wait(lambda: drained(port, 4))
    result = score(output, "restart", end)
    assert [r["spans"][-1]["traceId"] for r in server.records] == [first, second]
    assert result["critical_generated"] == 0 and result["recovered_unknown"] == 4
    assert end[PREFIX + "replayed_critical_spans_total"] == sum(s["status"]["code"] == 2 for s in server.records[1]["spans"])
    assert [r[0] for r in ledger(database)["groups"]] == [4, 2]
    write(output / "recovery.json", {"before": before, "after": ledger(database), "posts": server.records})
    return result


def capacity(binary, peer, root, output):
    database = root / "full.sqlite"
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, database, ["hold"] + ["confirm"] * 40)
        env.update(MCPGUARD_OTLP_SPOOL_DATABASE_KIB="64", MCPGUARD_OTLP_SPOOL_PROFILE="diagnostic",
                   MCPGUARD_OTLP_SPOOL_ROWS="40")
        with gateway_process(str(binary), peer, env=env) as port:
            try:
                issue(port, True)
                assert server.entered.wait(2)
                for _ in range(32):
                    issue(port, True)
                    if metrics(port)[PREFIX + "disk_full_transactions_total"]:
                        break
                def settled():
                    m = metrics(port)
                    return m if m[PREFIX + "disk_full_transactions_total"] and m[PREFIX + "buffered_spans_total"] + (
                        m[PREFIX + 'loss_spans_total{reason="spool_transaction_failure"}']) == m[PREFIX + "generated_spans_total"] else None
                blocked = wait(settled, seconds=.3)
                assert blocked[PREFIX + "database_peak_bytes"] <= 65536
            finally:
                server.release.set()
            final = wait(lambda: drained(port, blocked[PREFIX + "buffered_spans_total"] - 4), seconds=5)
    result = score(output, "full", final)
    assert result["critical_losses"]["spool_transaction_failure"] > 0 and result["unknown"] == 4
    write(output / "full-barrier.json", blocked)
    return result


def migration(binary, peer, root, output):
    path = root / "v3.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("PRAGMA application_id=1296257875; PRAGMA user_version=3;"
                         "CREATE TABLE batches(id INTEGER PRIMARY KEY AUTOINCREMENT,created INTEGER NOT NULL,"
                         "important INTEGER NOT NULL,state INTEGER NOT NULL,confirmed INTEGER,spans INTEGER NOT NULL,"
                         "payload BLOB NOT NULL,sha BLOB NOT NULL,wire_id INTEGER);")
        raw = b'[{"traceId":"fixture","spanId":"old","name":"before","status":{"code":2}}]'
        from hashlib import sha256
        db.execute("INSERT INTO batches(created,important,state,spans,payload,sha) VALUES(strftime('%s','now'),1,0,1,?,?)",
                   (raw, sha256(raw).digest()))
        db.commit()
    path.chmod(0o600)
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, path, ["confirm"])
        with gateway_process(str(binary), peer, env=env) as port:
            end = wait(lambda: drained(port, 1))
        assert len(server.records) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        assert db.execute("SELECT state,critical_count FROM batches").fetchone() == (2, None)
    result = score(output, "legacy", end)
    assert result["critical_confirmed_range"] == [0, 1] and result["legacy_claimed"] == 1
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="r2-") as tmp, documents_server(Peer) as peer:
        root = Path(tmp)
        output = args.output or root / "results"
        output.mkdir()
        report = {test.__name__:test(binary, peer, root, output) for test in
                  (pressure, responses, restart, capacity, migration)}
        write(output / "report.json", report)
        write(output / "manifest.json", {"binary":digest(binary), "test":digest(Path(__file__)),
            "sha256": {p.name:digest(p) for p in output.iterdir()}})
        print({k:(v["critical_generated"], v["critical_confirmed_range"]) for k,v in report.items()})
