"""Check producer-to-wire accounting across HTTP refusal, restart and partial reply."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from time import sleep

from m1 import documents_server, gateway_process
from m4 import env_for
from h2_telemetry_retention import wait
from p1_otlp_spool import call, Receiver
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_stream_experiment import digest, tree_hash


class MeteredReceiver(Receiver):
    def do_POST(self):
        self.server.wire_sizes.append(int(self.headers["Content-Length"]))
        super().do_POST()


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def stages(snapshot):
    return {key[len(PREFIX):]: value for key, value in snapshot.items() if key.startswith(PREFIX)}


def replay_snapshot(port, expected_bytes, seconds=4):
    # The worker publishes these counters individually. Require all of the
    # replay and receipt invariants in one poll, never a union of several polls.
    expected = {PREFIX + key: value for key, value in {
        "partial_batches_total": 1, "partial_confirmed_spans_total": 11,
        "replayed_groups_total": 3, "replayed_spans_total": 12,
        "claimed_groups_total": 3, "claimed_spans_total": 12,
        "replayed_bytes_total": expected_bytes, "claimed_bytes_total": expected_bytes,
        "generated_spans_total": 0,
    }.items()}
    expected["mcpguard_telemetry_export_spans_delivered_total"] = 11
    last = {}

    def ready():
        nonlocal last
        snapshot = metrics(port)
        last = {key: snapshot.get(key) for key in expected}
        if last == expected:
            return snapshot

    try:
        return wait(ready, seconds=seconds)
    except AssertionError as exc:
        raise AssertionError(f"Replay poll failed ({exc}), expected {expected}, last poll {last}") from exc


def run(binary, root, output):
    database = root / "spool.sqlite"
    with ExitStack() as stack:
        docs = stack.enter_context(documents_server())
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.arrivals, receiver.wire_sizes, receiver.mode, receiver.release_reply = [], [], "reject", Event()
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_SPOOL": str(database),
               "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "8", "MCPGUARD_OTLP_SPOOL_PROFILE": "diagnostic"}

        with gateway_process(str(binary), docs, env=env) as port:
            for attempt, pause in enumerate((.15, .25, .45, 0), 1):
                call(port)
                wait(lambda: metrics(port)["mcpguard_telemetry_export_failure_total"] == attempt)
                sleep(pause)
            for _ in range(3):
                call(port)
            initial = wait(lambda: snapshot if (snapshot := metrics(port))[PREFIX + "pending"] == 3 else None)
            assert initial[PREFIX + "replayed_groups_total"] == 0
            assert len(receiver.arrivals) == 4

        with closing(sqlite3.connect(database)) as db:
            first_rows = db.execute("SELECT state,spans,length(payload) FROM batches ORDER BY id").fetchall()
        assert [row[0] for row in first_rows] == [4] * 4 + [0] * 3
        first = stages(initial)
        assert first["serialized_spans_total"] == reconcile(initial)["generated"] == 28
        assert first["assembled_groups_total"] == len(first_rows) == 7
        # Each array of n spans adds n-1 commas and two brackets.
        assert first["serialized_bytes_total"] + 28 + 7 == first["assembled_bytes_total"]
        assert first["assembled_bytes_total"] == first["buffered_bytes_total"] == sum(row[2] for row in first_rows)
        assert first["claimed_bytes_total"] == sum(row[2] for row in first_rows if row[0] == 4)
        assert first["claimed_groups_total"] == first["unknown_batches_total"] == 4
        assert first["claimed_spans_total"] == initial["mcpguard_telemetry_failed_batch_spans_total"] == 16
        assert first["export_body_bytes_total"] == sum(receiver.wire_sizes)
        for key in ("producer_wait_ns_total", "assembly_ns_total", "export_ns_total", "group_residence_ns_total",
                    "claim_ns_total", "finish_ns_total"):
            assert first[key] > 0
        offset = len(receiver.arrivals)

        receiver.mode = "partial"
        with gateway_process(str(binary), docs, env=env) as port:
            expected_bytes = sum(row[2] for row in first_rows if row[0] == 0)
            assert expected_bytes > 0
            resumed = replay_snapshot(port, expected_bytes)
            assert resumed[PREFIX + "replayed_groups_total"] == 3
            assert resumed[PREFIX + "replayed_spans_total"] == 12
            assert resumed[PREFIX + "partial_confirmed_spans_total"] == 11
            assert resumed[PREFIX + "claimed_bytes_total"] == expected_bytes
            assert resumed[PREFIX + "replayed_bytes_total"] == resumed[PREFIX + "claimed_bytes_total"]
            assert resumed[PREFIX + "generated_spans_total"] == 0
            assert resumed["mcpguard_telemetry_export_spans_delivered_total"] == 11
            call(port)
            final = wait(lambda: snapshot if (snapshot := metrics(port))["mcpguard_telemetry_export_spans_delivered_total"] == 15
                         and snapshot[PREFIX + "claimed_spans_total"] == 16 else None)
            assert final[PREFIX + "replayed_spans_total"] == 12
            assert final[PREFIX + "replayed_groups_total"] == 3
            assert final[PREFIX + "replayed_bytes_total"] == resumed[PREFIX + "replayed_bytes_total"]
            assert final[PREFIX + "generated_spans_total"] == 4
            assert final[PREFIX + "claimed_groups_total"] == 4
            assert final[PREFIX + "export_body_bytes_total"] == sum(receiver.wire_sizes[offset:])
            assert final[PREFIX + "claimed_bytes_total"] == resumed[PREFIX + "claimed_bytes_total"] + final[PREFIX + "buffered_bytes_total"]
            assert final["mcpguard_telemetry_failed_batch_spans_total"] == 1
            assert final[PREFIX + "pending"] == 0 and final[PREFIX + "staging_spans"] == 0

        with closing(sqlite3.connect(database)) as db:
            members = db.execute("SELECT state,spans,confirmed,length(payload) FROM batches ORDER BY id").fetchall()
            deliveries = db.execute("SELECT state,groups,spans,confirmed FROM deliveries ORDER BY id").fetchall()
        assert all(row[2] is None for row in members if row[0] == 3)
        assert [row for row in deliveries if row[0] == 3] == [(3, 3, 12, 11)]
        assert len(receiver.arrivals) == 6 and len(receiver.wire_sizes) == 6
        known = [(span["traceId"], span["spanId"]) for row in receiver.arrivals for span in row["spans"]]
        assert len(set(known)) == len(known) == 32

    write(output / "snapshots.json", {"before_restart": initial, "after_replay": resumed, "after_new_request": final})
    write(output / "receiver.json", {"body_bytes": receiver.wire_sizes, "arrivals": receiver.arrivals})
    write(output / "ledger.json", {"members": members, "deliveries": deliveries})
    result = {"spans": len(known), "unique_spans": len(set(known)), "batch_attempts": len(deliveries),
              "unknown_batches": first["unknown_batches_total"], "partial_replay_groups": resumed[PREFIX + "replayed_groups_total"],
              "collector_body_bytes": sum(receiver.wire_sizes), "stored_bytes": sum(row[3] for row in members),
              "gateway_sha256": digest(binary)}
    write(output / "report.json", result)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(result))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l3-spool-") as scratch:
        root = Path(scratch)
        directory = args.output or root / "output"
        directory.mkdir()
        run(args.gateway.resolve(strict=True), root, directory)
