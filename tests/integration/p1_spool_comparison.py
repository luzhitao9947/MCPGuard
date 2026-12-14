"""Compare the three retention policies on one 2.2 binary and a fixed local outage."""
import argparse
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import random
import shutil
from statistics import quantiles
import tempfile
import time
from uuid import uuid4

from h2_telemetry_retention import Peer, Receiver, wait
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import exchange, message
from tools.v2_stream_experiment import digest, process_sample

PREFIX = "mcpguard_telemetry_"
SEED = 294617
MODES = ("critical", "fault-trace", "durable")


def save(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")


def measure(binary, directory, mode, database):
    directory.mkdir()
    audit = directory / "gateway.jsonl"
    samples = []
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server(Peer))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches = False, []
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(audit)}
        if mode == "durable":
            env["MCPGUARD_OTLP_SPOOL"] = str(database)
        else:
            env["MCPGUARD_OTLP_RETENTION"] = mode
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=env, include_pid=True))
        initial = process_sample(pid)

        def call(index, observed):
            identity = uuid4().hex
            failed = index % 2 == 0
            request = message("tools/call", identity, name="documents__search",
                              arguments={"query": "fixture-busy" if failed else "ordinary"})
            now = time.monotonic_ns()
            status, reply = exchange(port, request, {"Authorization": "Bearer " + TOKEN,
                "traceparent": f"00-{identity}-1234567890abcdef-01"})
            assert status == (503 if failed else 200) and reply["id"] == identity
            if observed:
                samples.append({"id": identity, "status": status, "ms": (time.monotonic_ns() - now) / 1e6})

        # Drive the same offered warm-up in each window. Measure offered/accepted groups separately.
        start = time.monotonic()
        for index in range(32):
            time.sleep(max(0, start + 0.11 * index - time.monotonic()))
            call(index, False)
        assert metrics(port)[PREFIX + "export_failure_total"] >= 5
        for index in range(72):
            call(index, True)
        wait(lambda: not metrics(port)[PREFIX + "queue_depth"])
        outage = metrics(port)
        intermediate = process_sample(pid)
        allocated = sum(path.stat().st_size for path in database.parent.glob(database.name + "*"))
        restored = time.monotonic()
        receiver.available = True

        def recovered():
            health = metrics(port)
            return (health[PREFIX + "export_spans_delivered_total"] and not health[PREFIX + "spool_pending"] and
                    not health[PREFIX + "critical_pending"])

        wait(recovered, seconds=12)
        final, terminal = metrics(port), process_sample(pid)
    if mode == "durable":
        assert final[PREFIX + "spool_errors_total"] == 0
        shutil.copyfile(database, directory / "spool.sqlite")
    accepted = [batch for batch in receiver.batches if batch["accepted"] and batch["at"] >= restored]
    ids = Counter((span["traceId"], span["spanId"]) for batch in accepted for span in batch["spans"])
    offered = {row["id"] for row in samples}
    records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    groups = {identity: [row for row in records if row["trace_id"] == identity] for identity in offered}
    def delivered(record):
        return (record["trace_id"], record["span_id"]) in ids

    critical = [record for group in groups.values() for record in group if record["failed"]]
    save(directory / "requests.json", samples)
    save(directory / "collector.json", receiver.batches)
    delays = [row["ms"] for row in samples]
    return {"mode": mode, "requests": len(samples),
            "critical_offered": 3 * sum(row["status"] == 503 for row in samples), "critical_observed": len(critical),
            "critical_delivered": sum(map(delivered, critical)),
            "groups_complete": sum(len(group) == 4 and all(map(delivered, group)) for group in groups.values()),
            "duplicates": sum(count - 1 for count in ids.values()), "disk_bytes_at_outage": allocated,
            "first_recovery_s": accepted[0]["at"] - restored, "last_recovery_s": accepted[-1]["at"] - restored,
            "cpu_ticks_outage": intermediate["cpu_ticks"] - initial["cpu_ticks"],
            "cpu_ticks_total": terminal["cpu_ticks"] - initial["cpu_ticks"], "peak_rss_kib": terminal["peak_rss_kib"],
            "p95_ms": quantiles(delays, n=20, method="inclusive")[-1],
            "p99_ms": quantiles(delays, n=100, method="inclusive")[-1], "outage": outage, "terminal": final}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir()
    binary = args.gateway.resolve(strict=True)
    randomizer = random.Random(SEED)
    windows = []
    with tempfile.TemporaryDirectory(prefix="mcpguard-p1-comparison-") as native:
        for rotation in range(2):
            for mode in randomizer.sample(MODES, len(MODES)):
                label = f"{rotation}-{mode}"
                result = measure(binary, root / label, mode, Path(native) / f"{label}.sqlite")
                windows.append({"rotation": rotation, **result})
                print({key: value for key, value in result.items() if key not in ("outage", "terminal")}, flush=True)
    save(root / "report.json", windows)
    save(root / "manifest.json", {"seed": SEED, "platform": platform.platform(), "gateway_sha256": digest(binary),
        "runner_sha256": digest(Path(__file__)), "sha256": {path.relative_to(root).as_posix(): digest(path)
                                                        for path in sorted(root.rglob("*")) if path.is_file()}})
