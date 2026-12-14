"""Run fixed-rate, loopback-only admission windows with accounted client misses."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import json
from pathlib import Path
import platform
import random
from statistics import quantiles
from threading import BoundedSemaphore
import time

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics

SEED = 741215
OFFERED_RATES = (12, 36, 72)
SERVER_WINDOW = 2
MAX_CLIENT_OUTSTANDING = 32


class Slow(DocumentsHandler):
    def dispatch(self, request):
        if request["method"] == "tools/call":
            time.sleep(0.08)
        super().dispatch(request)


class Fast(OperationsHandler):
    def fixture_reply(self, request_id, method, params):
        if method == "tools/call":
            time.sleep(0.004)
        super().fixture_reply(request_id, method, params)


def write(path, body):
    path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


def tail(rows):
    values = [row["offer_to_result_ms"] for row in rows if row["offer_to_result_ms"] is not None]
    if len(values) < 2:
        return {}
    levels = quantiles(values, n=100, method="inclusive")
    return {"p95_ms": levels[94], "p99_ms": levels[98]}


def targets(count, seed):
    order = ["fast" if index % 3 == 0 else "slow" for index in range(count)]
    random.Random(seed).shuffle(order)
    return order


def window(binary, directory, rate, mode, seed):
    directory.mkdir()
    count = rate * SERVER_WINDOW
    env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_MAX_ACTIVE": "3", "MCPGUARD_MAX_QUEUE": "12", "MCPGUARD_QUEUE_MS": "350",
           "MCPGUARD_DEADLINE_MS": "550", "MCPGUARD_DOCUMENTS_ACTIVE": "1", "MCPGUARD_OPERATIONS_ACTIVE": "2",
           "MCPGUARD_QUEUE_POLICY": mode}
    tokens = BoundedSemaphore(MAX_CLIENT_OUTSTANDING)
    rows, futures = [], []
    with (documents_server(Slow) as left, documents_server(Fast) as right,
          gateway_process(str(binary), left, right, env=env, include_pid=True) as (port, pid),
          ThreadPoolExecutor(MAX_CLIENT_OUTSTANDING) as pool):
        before = resource_sample(pid)
        start = time.monotonic_ns()

        def send(index, target, planned):
            sent = time.monotonic_ns()
            name = {"slow": "documents__search", "fast": "operations__add"}[target]
            args = {"query": "check"} if target == "slow" else {"left": 1, "right": 2}
            try:
                status, response = exchange(port, message("tools/call", index, name=name, arguments=args),
                                            {"Authorization": "Bearer " + TOKEN}, timeout=2)
                assert response["id"] == index, response
            except (HTTPException, OSError):
                status = None
            finally:
                tokens.release()
            done = time.monotonic_ns()
            return {"index": index, "target": target, "planned_ms": (planned - start) / 1e6, "status": status,
                    "client_capacity_miss": False, "client_lag_ms": (sent - planned) / 1e6,
                    "offer_to_result_ms": (done - planned) / 1e6, "sent_to_result_ms": (done - sent) / 1e6}

        for index, target in enumerate(targets(count, seed)):
            planned = start + index * 1_000_000_000 // rate
            sleep_for = (planned - time.monotonic_ns()) / 1e9
            if sleep_for > 0:
                time.sleep(sleep_for)
            if tokens.acquire(blocking=False):
                futures.append(pool.submit(send, index, target, planned))
            else:
                rows.append({"index": index, "target": target, "planned_ms": (planned - start) / 1e6, "status": None,
                             "client_capacity_miss": True, "client_lag_ms": None, "offer_to_result_ms": None,
                             "sent_to_result_ms": None})
        rows.extend(job.result() for job in futures)
        after = resource_sample(pid)
        state = metrics(port)
    assert len(rows) == count and len({row["index"] for row in rows}) == count
    report = {"rate": rate, "windows_seconds": SERVER_WINDOW, "mode": mode, "clients": MAX_CLIENT_OUTSTANDING,
              "offered": count, "sent": len(futures), "gateway_offered": state["mcpguard_proxy_offered_total"],
              "client_capacity_misses": count - len(futures),
              "transport_errors": sum(row["status"] is None and not row["client_capacity_miss"] for row in rows),
              "completed_ok": sum(row["status"] == 200 for row in rows),
              "rejected_503": sum(row["status"] == 503 for row in rows),
              "deadline_failures": sum(row["status"] == 504 for row in rows),
              "all_completed_tail": tail(rows), "peak_active": state["mcpguard_proxy_active_peak"],
              "peak_queued": state["mcpguard_proxy_queued_peak"], "queue_bypasses": state["mcpguard_proxy_queue_bypassed_total"],
              "gateway_lag_peak_us": state["mcpguard_reactor_timer_lag_peak_us"],
              "gateway_cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"], "gateway_peak_rss_kib": after["peak_rss_kib"]}
    for name in ("slow", "fast"):
        subset = [row for row in rows if row["target"] == name]
        report[name] = {"offered": len(subset), "completed_ok": sum(row["status"] == 200 for row in subset),
                        "rejected": sum(row["status"] == 503 for row in subset), "tail": tail(subset)}
    write(directory / "requests.json", sorted(rows, key=lambda row: row["index"]))
    write(directory / "metrics.json", state)
    write(directory / "report.json", report)
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", required=True, type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    args.output.mkdir()
    windows = []
    for rotation in range(2):
        order = [(rate, mode) for rate in OFFERED_RATES for mode in ("fifo", "disjoint")]
        random.Random(SEED + rotation).shuffle(order)
        for rate, mode in order:
            result = window(binary, args.output / f"{rotation}-{rate}-{mode}", rate, mode, SEED + rotation + rate)
            windows.append({"rotation": rotation, **result})
            print(json.dumps({"rotation": rotation, "rate": rate, "mode": mode,
                              "fast": result["fast"], "misses": result["client_capacity_misses"]}), flush=True)
    write(args.output / "report.json", windows)
    write(args.output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "source_tree_sha256": tree_hash(), "platform": platform.platform(), "seed": SEED,
        "sha256": {p.relative_to(args.output).as_posix(): digest(p) for p in sorted(args.output.rglob("*")) if p.is_file()}})
