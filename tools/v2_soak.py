"""Run a bounded mixed-load stability window with reload, SQLite contention and failed OTLP."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import csv
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import signal
import os
import sqlite3
import sys
import time
from statistics import quantiles

from tools.v2_stream_experiment import ROOT, digest, process_sample, tree_hash

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval, multi_entry
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_snapshot import HeldCatalog, reset_catalog, rpc, write_version
from u9_telemetry_backoff import Collector, metrics, start_collector


def request(port, ident):
    start = time.monotonic_ns()
    status, version, body = rpc(port, "tools/call", ident, TOKEN)
    return {"request": ident, "status": status, "config_version": version,
            "elapsed_us": (time.monotonic_ns() - start) // 1000,
            "reason": body.get("error", {}).get("data", {}).get("reason", "")}


def resource_sample(pid):
    paths = Path(f"/proc/{pid}")
    status = dict(line.split(":", 1) for line in (paths / "status").read_text().splitlines())
    return {**process_sample(pid), "rss_kib": int(status["VmRSS"].split()[0]), "threads": int(status["Threads"]),
            "descriptors": sum(1 for _ in (paths / "fd").iterdir())}


def append_csv(stream, rows):
    writer = csv.DictWriter(stream, fieldnames=rows[0])
    if stream.tell() == 0:
        writer.writeheader()
    writer.writerows(rows)


def append_window(stream, started, window_start, now, rows):
    tails = quantiles([row["elapsed_us"] for row in rows], n=20, method="inclusive")
    append_csv(stream, [{"end_elapsed_s": now - started, "requests": len(rows),
        "requests_per_s": len(rows) / (now - window_start), "p95_us": tails[-1],
        "baseline_unavailable": sum(row["reason"] == "baseline_unavailable" for row in rows)}])


def execute(binary, root, seconds, recover_otlp=False, include_streams=False, retain_critical=False, retain_fault_traces=False):
    binary_sha256, tree_sha256, runner_sha256 = digest(binary), tree_hash(), digest(Path(__file__))
    root.mkdir()
    window = []
    checkpoint = root / "checkpoint.json"
    checkpoint_next = 0
    request_count = completed_successes = rejected = 0
    stream_outcomes = dict.fromkeys(("slow_read", "client_cancel", "upstream_eof"), 0) if include_streams else {}
    became_available = None
    reset_catalog()
    with ExitStack() as stack:
        requests_file, health_file, windows_file = (stack.enter_context((root / name).open("x", newline="", encoding="utf-8"))
            for name in ("requests.csv", "health.csv", "windows.csv"))
        upstream = stack.enter_context(documents_server(HeldCatalog))
        extra_routes = ()
        if include_streams:
            from tools.v2_stream_soak import PacedOperations, stream
            operations = stack.enter_context(documents_server(PacedOperations))
            extra_routes = (entry("operations", operations, "add", max_active=4),)
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Collector, bind_and_activate=False))
        collector.server_bind()
        collector.arrivals = []
        initial, update, route_db, approvals, policy = (root / name for name in (
            "initial.json", "candidate.json", "route.sqlite", "pins.sqlite", "policy.json"))
        write_version(initial, "config-0", multi_entry(upstream, max_active=8), *extra_routes)
        policy.write_text('{"rules":[]}', encoding="utf-8")
        versions = {"config-0": digest(initial)}
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(initial), "MCPGUARD_ROUTE_RELOAD": str(update),
               "MCPGUARD_ROUTE_STATE": str(route_db), "MCPGUARD_BASELINES": str(approvals),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_METRICS": "on", "MCPGUARD_OTLP_PORT": str(collector.server_port)}
        if retain_critical or retain_fault_traces:
            env["MCPGUARD_OTLP_RETENTION"] = "fault-trace" if retain_fault_traces else "critical"
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(5 if include_streams else 4) as pool:
            assert rpc(port, token=TOKEN)[0] == 200
            approval(str(binary), approvals, "reader__search", pins(approvals, "@registry/reader__search", 0)[1])
            if include_streams:
                approval(str(binary), approvals, "operations__add", pins(approvals, "@registry/operations__add", 0)[1])
            started = time.monotonic()
            window_start = started
            turn = 0
            while time.monotonic() - started < seconds:
                turn += 1
                results = []
                if recover_otlp and became_available is None and time.monotonic() - started >= seconds / 2:
                    became_available = time.monotonic()
                    start_collector(collector, stack)
                version = f"config-{turn}"
                write_version(update, version, multi_entry(upstream, max_active=6 + 2 * (turn % 2)), *extra_routes)
                versions[version] = digest(update)
                if include_streams:
                    mode = ("slow_read", "client_cancel", "upstream_eof")[turn % 3]
                    streaming = pool.submit(stream, port, f"turn{turn}stream", mode)
                active = [pool.submit(request, port, f"turn{turn}normal{i}") for i in range(8)]
                change(port, pid, signal.SIGHUP, "published")
                results.extend({"condition": "normal_reload", **job.result()} for job in active)
                if include_streams:
                    observed = streaming.result()
                    assert observed["complete"] == (mode == "slow_read")
                    assert observed["interrupted_wire"] == (mode == "upstream_eof")
                    assert observed["progress"] == (4 if mode == "slow_read" else 1), observed
                    stream_outcomes[mode] += 1
                    results.append({"condition": mode, "request": observed["identity"], "status": observed["status"],
                                    "config_version": observed["config_version"], "elapsed_us": observed["elapsed_us"],
                                    "reason": "" if observed["complete"] else mode})
                with closing(sqlite3.connect(approvals, timeout=0)) as lock:
                    lock.execute("BEGIN IMMEDIATE")
                    held = [pool.submit(request, port, f"turn{turn}locked{i}") for i in range(4)]
                    results.extend({"condition": "sqlite_locked", **job.result()} for job in held)
                    lock.rollback()
                current = request(port, f"turn{turn}recovered")
                assert current["status"] == 200 and current["config_version"] == version, current
                results.append({"condition": "recovered", **current})
                append_csv(requests_file, results)
                request_count += len(results)
                completed_successes += sum(row["status"] == 200 and not row["reason"] for row in results)
                rejected += sum(row["reason"] == "baseline_unavailable" for row in results)
                for row in results:
                    assert row["config_version"] in versions, row
                    if row["condition"] == "sqlite_locked":
                        assert row["status"] == 403 and row["reason"] == "baseline_unavailable", row
                    else:
                        assert row["status"] == 200, row
                health, now = metrics(port), time.monotonic()
                sample = {"turn": turn, "elapsed_s": now - started, **resource_sample(pid),
                                "exports_failed": health["mcpguard_telemetry_export_failure_total"],
                                "queue_dropped": health["mcpguard_telemetry_dropped_total"],
                                "backoff_dropped": health.get("mcpguard_telemetry_backoff_spans_dropped_total"),
                                "delivered": health.get("mcpguard_telemetry_export_spans_delivered_total"),
                                "telemetry_queued": health.get("mcpguard_telemetry_queue_depth"),
                                "telemetry_critical_pending": health.get("mcpguard_telemetry_critical_pending"),
                                "telemetry_critical_delivered": health.get("mcpguard_telemetry_critical_delivered_total"),
                                "telemetry_context_delivered": health.get("mcpguard_telemetry_context_delivered_total"),
                                "active_requests": health["mcpguard_proxy_active_requests"],
                                "queued_requests": health["mcpguard_proxy_queued_requests"],
                                "upstream_transfers": health["mcpguard_upstream_requests"],
                                "pin_worker_pending": health.get("mcpguard_pin_worker_pending"),
                                "pin_worker_completed": health.get("mcpguard_pin_worker_completed_total"),
                                "pin_worker_queue_us": health.get("mcpguard_pin_worker_queue_us_total"),
                                "pin_worker_work_us": health.get("mcpguard_pin_worker_work_us_total"),
                                "pin_worker_unavailable": health.get("mcpguard_pin_worker_unavailable_total"),
                                "reactor_lag_peak_us": health["mcpguard_reactor_timer_lag_peak_us"],
                                "circuit_state": health.get('mcpguard_circuit_breaker_state{server="reader"}'),
                                "buffer_peak_bytes": health["mcpguard_app_buffer_peak_bytes"]}
                append_csv(health_file, [sample])
                if turn == 1:
                    first = sample
                    fd_min = fd_max = sample["descriptors"]
                fd_min = min(fd_min, sample["descriptors"])
                fd_max = max(fd_max, sample["descriptors"])
                window.extend(results)
                if now - window_start >= 5 or now - started >= seconds:
                    append_window(windows_file, started, window_start, now, window)
                    window_start = now
                    window.clear()
                if sample["elapsed_s"] >= checkpoint_next:
                    for evidence in (requests_file, health_file, windows_file):
                        evidence.flush()
                        os.fsync(evidence.fileno())
                    update_checkpoint = checkpoint.with_suffix(".tmp")
                    update_checkpoint.write_text(json.dumps({"state": "RUNNING", "requested_seconds": seconds,
                        "requests": request_count, "successes": completed_successes, "gateway_pid": pid,
                        "binary_sha256": binary_sha256, **sample}, indent=2), encoding="utf-8")
                    update_checkpoint.replace(checkpoint)
                    checkpoint_next += 60
                time.sleep(0.18)
            if window:
                append_window(windows_file, started, window_start, time.monotonic(), window)
    summary = {"turns": turn, "requests": request_count, "duration_s": sample["elapsed_s"],
               "successes": completed_successes,
               "baseline_unavailable": rejected,
               "exports_failed": sample["exports_failed"], "queue_dropped": sample["queue_dropped"],
               "peak_rss_kib": sample["peak_rss_kib"], "buffer_peak_bytes": sample["buffer_peak_bytes"],
               "backoff_dropped": sample["backoff_dropped"], "delivered": sample["delivered"],
               "stream_outcomes": stream_outcomes, "fd_min": fd_min, "fd_max": fd_max,
               "rss_kib_start": first["rss_kib"], "rss_kib_end": sample["rss_kib"],
               "first_export_after_recovery_s": collector.arrivals[0] - became_available if collector.arrivals else None}
    (root / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    manifest = {"binary_sha256": binary_sha256, "tree_sha256": tree_sha256, "runner_sha256": runner_sha256,
                "config_version_sha256": versions, "requested_seconds": seconds,
                "config_sha256": {name: digest(root / name) for name in ("initial.json", "policy.json", "candidate.json")},
                "recover_otlp": recover_otlp, "include_streams": include_streams, "retain_critical": retain_critical,
                "retain_fault_traces": retain_fault_traces,
                "stream_fixture_sha256": digest(ROOT / "tools/v2_stream_soak.py") if include_streams else None,
                "cpu_clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
                "data_sha256": {name: digest(root / name) for name in ("requests.csv", "health.csv", "windows.csv", "summary.json")}}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    assert summary["exports_failed"] > 0
    if recover_otlp:
        assert summary["first_export_after_recovery_s"] is not None
    update_checkpoint = checkpoint.with_suffix(".tmp")
    update_checkpoint.write_text(json.dumps({"state": "VERIFIED", "requested_seconds": seconds,
                                            "binary_sha256": binary_sha256, **summary}, indent=2), encoding="utf-8")
    update_checkpoint.replace(checkpoint)
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--seconds", choices=range(5, 7201), default=60, type=int, metavar="SECONDS")
    cli.add_argument("--recover-otlp", action="store_true")
    cli.add_argument("--include-streams", action="store_true")
    retention = cli.add_mutually_exclusive_group()
    retention.add_argument("--retain-critical", action="store_true")
    retention.add_argument("--retain-fault-traces", action="store_true")
    args = cli.parse_args()
    print(json.dumps(execute(args.gateway.resolve(strict=True), args.output, args.seconds, args.recover_otlp,
                             args.include_streams, args.retain_critical, args.retain_fault_traces)))
