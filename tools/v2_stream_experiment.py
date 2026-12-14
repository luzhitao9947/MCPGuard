"""Produce a fresh paired streaming-security pilot and preserve every observation."""
import argparse
from contextlib import closing
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from m1 import documents_server, gateway_process
from m3 import GOOD_RESULT, MutableDocuments, TOOL, state
from m4 import env_for
from u3_approval_worker import metric
from u3_registry import TOKEN
from u4_secure_stream import tool_call


MARKER = "fixture-block"
MODES = ("pass", "event", "buffer")
CASES = ("normal", "result", "notice")


class EvidenceStream(MutableDocuments):
    def fixture_reply(self, request_id, method, params):
        if method != "tools/call":
            return super().fixture_reply(request_id, method, params)
        case = request_id.rsplit("-", 2)[1]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for index in (1, 2, 3):
            notice = {"jsonrpc": "2.0", "method": "notifications/progress",
                      "params": {"progressToken": "fixture", "progress": index,
                                 "message": MARKER if case == "notice" and index == 2 else "progress"}}
            self.wfile.write(b"data: " + json.dumps(notice).encode() + b"\n\n")
            time.sleep(0.008)
        result = {**GOOD_RESULT, "resultType": "complete"}
        if case == "result":
            result["structuredContent"] = {"hit": MARKER}
        final = {"jsonrpc": "2.0", "id": request_id, "result": result}
        self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")


def observe(port, request_id, case):
    started = time.perf_counter_ns()
    with closing(tool_call(port, request_id)) as connection:
        response = connection.getresponse()
        headers = time.perf_counter_ns()
        first_event = None
        if response.getheader("Content-Type", "").startswith("text/event-stream"):
            prefix = response.readline()
            if prefix:
                first_event = time.perf_counter_ns()
            wire = prefix + response.read()
            frames = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")]
            final = next((message for message in reversed(frames) if message.get("id") == request_id), {})
        else:
            wire = response.read()
            frames = []
            final = json.loads(wire)
        end = time.perf_counter_ns()
        content = final.get("result", {}).get("structuredContent", {})
        return {"request": request_id, "case": case, "http_status": response.status,
                "valid_terminal": final.get("id") == request_id, "result_delivered": "hit" in content,
                "marker_released": MARKER.encode() in wire, "events": len(frames), "bytes": len(wire),
                "headers_ms": (headers - started) / 1e6, "final_ms": (end - started) / 1e6,
                "first_event_ms": (first_event - started) / 1e6 if first_event else None}


def process_sample(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()
    rss = next(line for line in Path(f"/proc/{pid}/status").read_text().splitlines() if line.startswith("VmHWM:"))
    return {"cpu_ticks": int(fields[11]) + int(fields[12]), "peak_rss_kib": int(rss.split()[1])}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def tree_hash():
    paths = [ROOT / "CMakeLists.txt", Path(__file__).resolve()]
    paths.extend(path for directory in ("src", "include") for path in (ROOT / directory).rglob("*") if path.is_file())
    rows = [(path.relative_to(ROOT).as_posix(), digest(path)) for path in sorted(paths)]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def run(binary, output, count):
    output.mkdir()
    all_requests, runs, policies = [], [], {}
    state()
    with documents_server(EvidenceStream) as upstream:
        for repeat in range(3):
            # Rotate order so each configuration occupies each temporal position once.
            for mode in MODES[repeat:] + MODES[:repeat]:
                name = f"{mode}-{repeat}"
                policy = output / f"{name}.json"
                configuration = {"rules": [{"id": "fixture_rule", "scope": "output",
                                             "action": "DENY", "pattern": MARKER}]}
                if mode == "buffer":
                    configuration["secureStreamTools"] = [TOOL]
                policy.write_text(json.dumps(configuration), encoding="utf-8")
                policies[policy.name] = digest(policy)
                env = {**env_for("", "off"), "MCPGUARD_SECURITY": "off" if mode == "pass" else "full",
                       "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(output / f"{name}.sqlite"),
                       "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on"}
                with gateway_process(str(binary), upstream, env=env, include_pid=True) as (port, pid):
                    observe(port, f"{name}-normal-warmup", "normal")
                    before = process_sample(pid)
                    started = time.perf_counter_ns()
                    rows = [{"mode": mode, "repeat": repeat, **observe(port, f"{name}-{case}-{index}", case)}
                            for index in range(count) for case in CASES]
                    window = (time.perf_counter_ns() - started) / 1e9
                    after = process_sample(pid)
                    runs.append({"mode": mode, "repeat": repeat, "requests": len(rows),
                                 "elapsed_s": window, "request_rate": len(rows) / window,
                                 "cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"],
                                 "peak_rss_kib": after["peak_rss_kib"],
                                 "app_buffer_peak_bytes": metric(port, "mcpguard_app_buffer_peak_bytes")})
                    all_requests.extend(rows)
    write_csv(output / "streaming_security.csv", all_requests)
    write_csv(output / "streaming_runs.csv", runs)
    summary = {}
    for mode in MODES:
        rows = [row for row in all_requests if row["mode"] == mode]
        normals = [row for row in rows if row["case"] == "normal"]
        medians = [statistics.median(row["final_ms"] for row in normals if row["repeat"] == repeat)
                   for repeat in range(3)]
        middle, stddev = statistics.mean(medians), statistics.stdev(medians)
        span = 4.303 * stddev / math.sqrt(3)
        summary[mode] = {"normal_completed": sum(row["result_delivered"] for row in normals),
                         "normal_attempted": len(normals),
                         "marker_released": {case: sum(row["case"] == case and row["marker_released"] for row in rows)
                                             for case in CASES if case != "normal"},
                         "normal_repeat_median_ms": medians, "mean_of_repeat_medians_ms": middle,
                         "repeat_stddev_ms": stddev, "ci95_ms": [middle - span, middle + span]}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    deps = subprocess.check_output(["pkg-config", "--modversion", "libevent", "libcurl", "icu-uc", "sqlite3"],
                                   text=True).splitlines()
    manifest = {"study": "streaming pilot", "binary_sha256": digest(binary), "tree_sha256": tree_hash(),
                "platform": platform.platform(), "cpu_count": len(os.sched_getaffinity(0)),
                "dependencies": dict(zip(("libevent", "libcurl", "icu", "sqlite"), deps)),
                "repeats": 3, "per_case_per_repeat": count, "warmup_per_instance": 1,
                "cpu_clock_ticks_per_second": os.sysconf("SC_CLK_TCK"), "config_sha256": policies,
                "data_sha256": {name: digest(output / name)
                                for name in ("streaming_security.csv", "streaming_runs.csv", "summary.json")}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    assert all(row["valid_terminal"] for row in all_requests)
    assert all(group["normal_completed"] == group["normal_attempted"] for group in summary.values())
    assert summary["pass"]["marker_released"] == {"result": 3 * count, "notice": 3 * count}
    assert all(summary[mode]["marker_released"] == {"result": 0, "notice": 0} for mode in ("event", "buffer"))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--per-case", type=int, choices=range(1, 101), default=5, metavar="COUNT")
    args = parser.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output, args.per_case)))
