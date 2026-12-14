"""Check in-flight ownership under row pressure, expiry and a small SQLite file."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import tempfile
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, wait
from l3_async_export import INFLIGHT, check_wire, drained, receiver_fixture
from l3_export_barrier import at
from s2_principals import write
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics


def issue(port, important=False):
    identity = uuid4().hex
    request = message("tools/call", identity, name="documents__search",
                      arguments={"query": "fixture-busy" if important else "闸门"})
    status, body = exchange(port, request, {"Authorization": "Bearer " + TOKEN,
                                          "traceparent": f"00-{identity}-1234567890abcdef-01"})
    assert body["id"] == identity and status == (503 if important else 200)
    return identity


def rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        table = db.execute("SELECT id,state,important,created,payload,length(sha) FROM batches ORDER BY id")
        return [{"id": key, "state": state, "important": bool(important), "created": created,
                 "payload_bytes": len(payload), "digest_bytes": digest_size,
                 "trace": json.loads(payload)[0]["traceId"] if payload else None}
                for key, state, important, created, payload, digest_size in table]


def checkpoint(port, expected, limit=.30):
    return wait(lambda: m if (m := metrics(port))[PREFIX + "pending"] == expected and m[INFLIGHT] == 1
                and not m["mcpguard_telemetry_queue_depth"] and not m[PREFIX + "staging_spans"] else None, seconds=limit)


def bounded_rows(binary, output, native, upstream):
    database = native / "three.sqlite"
    with ExitStack() as stack:
        receiver, env = receiver_fixture(stack, database, ["hold", "confirm", "confirm"])
        env.update(MCPGUARD_OTLP_SPOOL_ROWS="3", MCPGUARD_OTLP_SPOOL_DATABASE_KIB="64")
        try:
            with gateway_process(str(binary), upstream, env=env) as port:
                first = issue(port)
                assert receiver.entered.wait(2)
                victim, regular = issue(port), issue(port)
                checkpoint(port, 3)
                before = rows(database)
                assert [row["trace"] for row in before] == [first, victim, regular]
                critical = issue(port, True)
                evicted = PREFIX + 'loss_spans_total{reason="spool_priority_eviction"}'
                wait(lambda: metrics(port)[evicted] == 4, seconds=.2)
                denied = issue(port)
                refused = PREFIX + 'loss_spans_total{reason="spool_row_limit"}'
                at_limit = wait(lambda: m if (m := metrics(port))[refused] == 4 else None, seconds=.2)
                live = rows(database)
                assert live[0] == before[0] and live[0]["state"] == 1
                assert [row["trace"] for row in live] == [first, regular, critical] and live[-1]["important"]
                assert at_limit[INFLIGHT] == 1 and at_limit[PREFIX + "pending"] == 3
                assert len(receiver.records) == 1
            stopped = rows(database)
            assert [row["state"] for row in stopped] == [4, 0, 0]
        finally:
            receiver.release.set()
        assert receiver.departed.wait(2)
        with gateway_process(str(binary), upstream, env=env) as port:
            end = wait(lambda: drained(port, 8))
        check_wire(receiver.records, 3)
        assert [row["spans"][-1]["traceId"] for row in receiver.records] == [first, critical, regular]
        assert end[PREFIX + "replayed_groups_total"] == 2
        final = rows(database)
        assert [row["state"] for row in final] == [4, 2, 2]
        write(output / "rows.json", {"before_eviction": before, "under_pressure": live, "after_stop": stopped,
              "after_recovery": final, "refused_trace": denied, "snapshot": at_limit, "accounting": reconcile(at_limit),
              "end": end, "records": receiver.records})
        return {"unknown": 1, "priority_evicted_spans": at_limit[evicted], "row_limit_spans": at_limit[refused],
                "critical_before_ordinary": True, "restored_groups": end[PREFIX + "replayed_groups_total"]}


def expiry(binary, output, native, upstream):
    database = native / "expiry.sqlite"
    with ExitStack() as stack:
        receiver, env = receiver_fixture(stack, database, ["hold", "confirm"])
        env.update(MCPGUARD_OTLP_SPOOL_ROWS="4", MCPGUARD_OTLP_SPOOL_TTL_S="1", MCPGUARD_OTLP_SPOOL_DATABASE_KIB="64")
        with gateway_process(str(binary), upstream, env=env) as port:
            origin = monotonic_ns()
            at(origin, 770)
            first = issue(port)
            try:
                assert receiver.entered.wait(2)
                waiting = issue(port)
                checkpoint(port, 2)
                before = rows(database)
                assert [row["trace"] for row in before] == [first, waiting]
                assert before[0]["created"] == before[1]["created"]
                at(origin, 1050)
                current = issue(port)
                snapshot = wait(lambda: m if (m := metrics(port))[PREFIX + "expired_batches_total"] == 1
                                and m[PREFIX + "buffered_spans_total"] == 12 else None, seconds=.15)
                live = rows(database)
                assert snapshot[INFLIGHT] == 1 and snapshot[PREFIX + "pending"] == 2
                assert live[0] == before[0] and live[0]["state"] == 1
                assert live[1]["state"] == 6 and live[1]["payload_bytes"] == live[1]["digest_bytes"] == 0
                assert live[2]["trace"] == current and live[2]["created"] > live[0]["created"]
            finally:
                receiver.release.set()
            end = wait(lambda: drained(port, 4))
        check_wire(receiver.records, 2)
        assert [row["spans"][-1]["traceId"] for row in receiver.records] == [first, current]
        final = rows(database)
        assert [row["state"] for row in final] == [4, 6, 2]
        write(output / "expiry.json", {"before_expiry": before, "after_expiry": live, "final": final,
              "snapshot": snapshot, "end": end, "records": receiver.records})
        return {"inflight_survived_expiry": True, "expired_groups": end[PREFIX + "expired_batches_total"],
                "unknown_groups": end[PREFIX + "unknown_batches_total"], "delivered_spans": end["mcpguard_telemetry_export_spans_delivered_total"]}


def physical_capacity(binary, output, native, upstream):
    database = native / "physical.sqlite"
    with ExitStack() as stack:
        receiver, env = receiver_fixture(stack, database, ["hold"] + ["confirm"] * 24)
        env.update(MCPGUARD_OTLP_SPOOL_DATABASE_KIB="64", MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB="256",
                   MCPGUARD_OTLP_SPOOL_ROWS="32", MCPGUARD_OTLP_SPOOL_PROFILE="diagnostic")
        try:
            with gateway_process(str(binary), upstream, env=env) as port:
                offered = [issue(port)]
                assert receiver.entered.wait(2)
                for _ in range(24):
                    offered.append(issue(port))
                    if metrics(port)[PREFIX + "disk_full_transactions_total"]:
                        break
                sample = wait(lambda: m if (m := metrics(port))[PREFIX + "disk_full_transactions_total"] and
                              not m["mcpguard_telemetry_queue_depth"] and not m[PREFIX + "staging_spans"] else None, seconds=.2)
                live = rows(database)
                alerts = reconcile(sample)
                write(output / "physical-pressure.json", {"offered": offered, "snapshot": sample, "live": live, "accounting": alerts})
                assert alerts["loss_spans_by_reason"]["spool_transaction_failure"] > 0
                assert sample[INFLIGHT] == 1 and sample[PREFIX + "database_peak_bytes"] <= 65536
                assert sample[PREFIX + "journal_peak_bytes"] > 0
                assert live[0]["state"] == 1 and live[0]["trace"] == offered[0] and len(live) < len(offered)
                assert all(row["state"] == 0 for row in live[1:])
            stopped = rows(database)
            assert [row["state"] for row in stopped] == [4] + [0] * (len(live) - 1), stopped
        finally:
            receiver.release.set()
        assert receiver.departed.wait(2)
        with gateway_process(str(binary), upstream, env=env) as port:
            end = wait(lambda: drained(port, 4 * (len(live) - 1)))
        check_wire(receiver.records, len(live))
        assert [item["spans"][-1]["traceId"] for item in receiver.records] == [row["trace"] for row in live]
        final = rows(database)
        assert [row["state"] for row in final] == [4] + [2] * (len(live) - 1)
        write(output / "physical-recovery.json", {"after_stop": stopped, "recovered": final, "end": end, "records": receiver.records})
        return {"offered": len(offered), "persisted": len(live), "confirmed_after_restart": len(live) - 1,
                "db_peak_bytes": sample[PREFIX + "database_peak_bytes"], "disk_peak_bytes": sample[PREFIX + "disk_peak_bytes"],
                "journal_peak_bytes": sample[PREFIX + "journal_peak_bytes"], "sqlite_full_count": sample[PREFIX + "disk_full_transactions_total"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="l3-async-bounds-") as tmp, documents_server(Peer) as upstream:
        root = Path(tmp)
        output = args.output or root / "results"
        output.mkdir()
        report = {"rows": bounded_rows(binary, output, root, upstream), "expiry": expiry(binary, output, root, upstream),
                  "physical": physical_capacity(binary, output, root, upstream)}
        write(output / "report.json", report)
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
            "runner_sha256": digest(Path(__file__)), "fixture_sha256": digest(Path(__file__).with_name("l3_async_export.py")),
            "sha256": {item.name: digest(item) for item in output.iterdir()}})
        print(json.dumps(report))
