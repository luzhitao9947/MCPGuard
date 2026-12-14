"""Test a blocked checkpoint writer, missed offers, and terminal reconciliation with a real gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from time import monotonic_ns
from unittest.mock import patch

import l1_capacity
from servers.operations import OperationsHandler
from tools import l1_checkpoints
from tools.v2_stream_experiment import digest


def settings(binary, output):
    return argparse.Namespace(gateway=binary, output=output, policies=["branch"], phase_audit=True,
        checkpoint_offers=1, rates=[8], mix=["fast"], full=False, telemetry="off", subscriptions=False,
        require_complete=True, fixed_concurrency=False, seed=741215, seconds=1, clients=2, burst=1,
        active=5, queue=16, queue_ms=350, deadline_ms=650, slow_slots=1, fast_slots=4,
        slow_ms=80, fast_ms=4, tail_ms=0, actor_limit=8, consumer_ms=0, producer_ms=25, fault_delay_ms=0)


def blocked_sync(binary, output):
    entered, release, later = Event(), Event(), Event()
    events = []
    sync = l1_checkpoints.fsync
    reply = OperationsHandler.fixture_reply
    writer_threads = set()

    def held(fd):
        writer_threads.add(get_ident())
        if not entered.is_set():
            events.append({"event": "first_fsync_entered", "time_ns": monotonic_ns()})
            entered.set()
            if not release.wait(5):
                raise TimeoutError("No release during first fsync")
        sync(fd)

    def observed(handler, identity, method, params):
        if method == "tools/call" and entered.is_set() and not release.is_set():
            events.append({"event": "upstream_call", "id": identity, "time_ns": monotonic_ns()})
            if sum(row["event"] == "upstream_call" for row in events) >= 3:
                later.set()
        return reply(handler, identity, method, params)

    options = settings(binary, output)
    with (patch.object(l1_checkpoints, "fsync", held), patch.object(OperationsHandler, "fixture_reply", observed),
          ThreadPoolExecutor(1) as outer):
        future = outer.submit(l1_capacity.run, options, output)
        try:
            assert entered.wait(6) and later.wait(3) and not future.done(), events
            first = (output / "branch/requests.jsonl").read_text(encoding="utf-8").splitlines()
            assert len(first) == 1 and json.loads(first[0])["id"] == 0
        finally:
            events.append({"event": "first_fsync_released", "time_ns": monotonic_ns()})
            release.set()
        [summary] = future.result(timeout=12)
    journal = summary["checkpoint"]
    assert len(writer_threads) == 1 and journal["rows"] == 8 and journal["largest_batch"] >= 2
    assert 1 < journal["syncs"] < 8 and summary["all"]["semantic_success"] == 8
    assert summary["phase_audit"]["sent_without_terminal"] == 0
    assert all(item["phases"] for item in json.loads((output / "branch/requests.json").read_text()))
    return {"barrier": events, "journal": journal, "writer_threads": len(writer_threads)}


def missed_offers(binary, output):
    options = settings(binary, output)
    options.require_complete = False
    options.mix = ["slow"]
    options.clients = 1
    options.slow_ms = 160
    options.rates = [4]
    options.checkpoint_offers = 3
    plan = l1_capacity.schedule(options.rates, 1, options.mix, 4, options.seed, 0)
    # The first offer is already late. The rest form one burst sharing a single client slot.
    plan[0]["planned_ns"] = -1_000_000_000
    with patch.object(l1_capacity, "schedule", return_value=plan):
        [summary] = l1_capacity.run(options, output)
    assert summary["all"]["client"] == {"schedule_miss": 1, "capacity_miss": 2, "answered": 1}
    assert summary["checkpoint"]["rows"] == 4 and summary["gateway_offered"] == 1
    return summary["all"]["client"]


def failed_writer(binary, output):
    options = settings(binary, output)
    options.rates = [2]
    options.checkpoint_offers = 2
    try:
        with patch.object(l1_checkpoints, "fsync", side_effect=OSError("synthetic sync failure")):
            l1_capacity.run(options, output)
    except OSError as error:
        assert str(error) == "synthetic sync failure"
    else:
        raise AssertionError("Checkpoint error was ignored")
    assert not (output / "manifest.json").exists() and not (output / "branch/summary.json").exists()


def damaged_journal(original, native):
    rows = (original / "requests.jsonl").read_text().splitlines(keepends=True)
    (native / "requests.json").write_bytes((original / "requests.json").read_bytes())
    altered = {**json.loads(rows[0]), "client": "altered"}
    cases = {"missing": rows[:-1], "repeated": rows + rows[:1], "changed": [json.dumps(altered) + "\n", *rows[1:]],
             "truncated": [*rows[:-1], rows[-1].strip()]}
    for name, lines in cases.items():
        (native / "requests.jsonl").write_text("".join(lines))
        try:
            l1_checkpoints.verify_journal(native, len(rows))
        except ValueError:
            continue
        raise AssertionError(f"Invalid {name} journal passed")
    return list(cases)


def oversized_plan(binary, output):
    options = settings(binary, output)
    options.rates, options.seconds = [288, 288], 120
    with patch.object(l1_capacity, "schedule", side_effect=AssertionError("oversized plan was allocated")):
        try:
            l1_capacity.run(options, output)
        except ValueError as error:
            assert "35,000-offer" in str(error) and not output.exists()
        else:
            raise AssertionError("Oversized plan was allowed")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with TemporaryDirectory(prefix="l1-checkpoint-test-") as tmp:
        native = Path(tmp)
        root = args.output or native / "results"
        root.mkdir()
        binary = args.gateway.resolve(strict=True)
        report = {"gateway_sha256": digest(binary), "blocked_sync": blocked_sync(binary, root / "blocked"),
                  "misses": missed_offers(binary, root / "misses")}
        failed_writer(binary, native / "failed-writer")
        report["sync_failure_rejected"] = True
        oversized_plan(binary, native / "oversized")
        report["oversized_plan_rejected_before_allocation"] = True
        report["rejected_journals"] = damaged_journal(root / "blocked/branch", native)
        l1_capacity.write(root / "report.json", report)
        l1_capacity.write(root / "manifest.json", {"runner_sha256": digest(Path(__file__)),
            "sha256": {str(path.relative_to(root)): digest(path) for path in root.rglob("*") if path.is_file()}})
        print(json.dumps(report))
