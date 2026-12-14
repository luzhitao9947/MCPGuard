"""Paired, isolated v1/v2 transport pilot without replaying any historical run."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time

from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import ROOT, digest, process_sample, tree_hash, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for


LARGE_SIZE = 128 * 1024
STREAM_COUNT = 48
WORKLOADS = ("short", "large", "stream", "slow")
SCHEDULES = ("fixed_concurrency", "fixed_arrival")


class Payload(DocumentsHandler):
    def do_POST(self):
        rpc = self.read_mcp_request()
        if not rpc:
            return
        mode = rpc["params"]["arguments"]["query"]
        if mode in ("short", "large"):
            size = LARGE_SIZE if mode == "large" else 64
            self.reply(rpc["id"], result={"content": [], "structuredContent": {"body": "x" * size}})
            return

        def event(value):
            self.wfile.write(b"data: " + json.dumps(value).encode() + b"\n\n")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for index in range(STREAM_COUNT):
                event({"jsonrpc": "2.0", "method": "notifications/progress",
                       "params": {"progressToken": "pilot", "progress": index + 1, "message": "p" * 4096}})
            event({"jsonrpc": "2.0", "id": rpc["id"], "result": {"resultType": "complete",
                   "content": [], "structuredContent": {"body": "done"}}})
        except (BrokenPipeError, ConnectionResetError):
            pass


def request(port, mode, identity, planned_ns):
    started = time.perf_counter_ns()
    payload = message("tools/call", identity, name="documents__search", arguments={"query": mode})
    payload["params"]["_meta"]["progressToken"] = "pilot"
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call",
               "Mcp-Name": "documents__search", "Connection": "close"}
    status, amount, first_ns = 0, 0, None
    complete, received_events, error = False, 0, ""
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as client:
            client.request("POST", "/mcp", json.dumps(payload), headers)
            reply = client.getresponse()
            status = reply.status
            if reply.getheader("Content-Type", "").startswith("text/event-stream"):
                terminal = {}
                while prefix := reply.readline(8193):
                    amount += len(prefix)
                    if mode == "slow":
                        time.sleep(0.002)
                    if prefix.startswith(b"data: "):
                        first_ns = first_ns or time.perf_counter_ns()
                        frame = json.loads(prefix[6:])
                        if frame.get("method") == "notifications/progress":
                            received_events += 1
                        elif frame.get("id") == identity:
                            terminal = frame
                complete = status == 200 and received_events == STREAM_COUNT and \
                    terminal.get("result", {}).get("structuredContent", {}).get("body") == "done"
            else:
                body = reply.read()
                amount = len(body)
                terminal = json.loads(body)
                result = terminal.get("result", {}).get("structuredContent", {}).get("body", "")
                expected = LARGE_SIZE if mode == "large" else 64
                complete = status == 200 and terminal.get("id") == identity and len(result) == expected
    except (OSError, http.client.HTTPException, ValueError) as problem:
        error = type(problem).__name__
    end = time.perf_counter_ns()
    return {"request": identity, "status": status, "complete": complete, "body_bytes": amount,
            "events": received_events, "error_class": error,
            "launch_lag_ms": (started - planned_ns) / 1e6 if planned_ns else None,
            "first_event_ms": (first_ns - started) / 1e6 if first_ns else None, "elapsed_ms": (end - started) / 1e6}


def stage(port, pid, mode, schedule, count):
    for i in range(2):
        request(port, mode, f"warm-{i}", None)
    before = process_sample(pid)
    started = time.perf_counter_ns()
    rows = []
    with ThreadPoolExecutor(max_workers=4) as workers:
        jobs = []
        for index in range(count):
            due = started + index * 3000000 if schedule == "fixed_arrival" else None
            if due:
                time.sleep(max(0.0, (due - time.perf_counter_ns()) / 1e9))
            jobs.append(workers.submit(request, port, mode, f"sample-{index}", due))
        rows = [job.result() for job in jobs]
    window = (time.perf_counter_ns() - started) / 1e9
    after = process_sample(pid)
    successful = [row["elapsed_ms"] for row in rows if row["complete"]]
    return rows, {"offered": count, "completed": len(successful), "window_s": window,
                  "goodput": len(successful) / window, "cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"],
                  "peak_rss_kib": after["peak_rss_kib"],
                  "success_p95_ms": sorted(successful)[math.ceil(0.95 * len(successful)) - 1] if successful else None}


def run(old, latest, output, count):
    output.mkdir()
    stages, observations = [], []
    order = ("v1", "v2")
    binaries = {"v1": old, "v2": latest}
    for repeat in range(3):
        sequence = order if repeat % 2 == 0 else tuple(reversed(order))
        with documents_server(Payload, backlog=32) as upstream:
            for mode in WORKLOADS:
                for schedule in SCHEDULES:
                    for label in sequence:
                        with gateway_process(str(binaries[label]), upstream, env=env_for("", "off"),
                                             include_pid=True) as (port, pid):
                            rows, report = stage(port, pid, mode, schedule, count)
                        tag = {"version": label, "repeat": repeat, "workload": mode, "schedule": schedule}
                        observations.extend({**tag, **row} for row in rows)
                        stages.append({**tag, **report})
    write_csv(output / "performance_v2.csv", observations)
    write_csv(output / "performance_windows.csv", stages)
    summaries = {}
    for label in binaries:
        groups = {}
        for mode in WORKLOADS:
            for schedule in SCHEDULES:
                rows = [row for row in stages if row["version"] == label and row["workload"] == mode
                        and row["schedule"] == schedule]
                goodput = [row["goodput"] for row in rows]
                mean = statistics.mean(goodput)
                spread = statistics.stdev(goodput)
                width = 4.303 * spread / math.sqrt(len(goodput))
                groups[f"{mode}/{schedule}"] = {
                    "completed": sum(row["completed"] for row in rows), "offered": sum(row["offered"] for row in rows),
                    "goodput_repeat_mean": mean, "goodput_repeat_stddev": spread, "goodput_ci95": [mean - width, mean + width],
                    "success_p95_ms_by_repeat": [row["success_p95_ms"] for row in rows]}
        summaries[label] = groups
    (output / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
    metadata = {"namespace": "loopback", "platform": platform.platform(), "tree_sha256": tree_hash(),
                "runner_sha256": digest(Path(__file__)), "seconds_per_cpu_tick": 1 / os.sysconf("SC_CLK_TCK"),
                "library_versions": subprocess.check_output(
                    ["pkg-config", "--modversion", "libevent", "libcurl", "icu-uc", "sqlite3"], text=True).splitlines(),
                "baseline_binary_sha256": digest(old), "current_binary_sha256": digest(latest),
                "mode": "SECURITY_OFF, no faults", "max_clients": 4,
                "fixed_arrival_target_ms": 3, "warmup_per_window": 2, "samples_per_window": count,
                "repeat_count": 3, "large_body_bytes": LARGE_SIZE, "stream_events": STREAM_COUNT,
                "data_sha256": {name: digest(output / name) for name in
                                ("performance_v2.csv", "performance_windows.csv", "summary.json")}}
    (output / "manifest.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    assert all(item["completed"] == item["offered"] for version in summaries.values()
               for case, item in version.items() if case.startswith("short/"))
    return summaries


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--baseline", type=Path, required=True)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--count", type=int, default=8, choices=range(4, 65), metavar="COUNT")
    args = cli.parse_args()
    print(json.dumps(run(args.baseline.resolve(strict=True), args.gateway.resolve(strict=True), args.output, args.count)))
