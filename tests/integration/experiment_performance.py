"""Measure local HTTP round trips and a bounded large-SSE workload."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import http.client
import json
import os
from pathlib import Path
import secrets
import threading
import time

from m1 import documents_server, gateway_process
from m2 import StreamFixture, parse_events
from m4 import env_for, lookup
from servers.documents import DocumentsHandler
from agents.deterministic import VERSION, message

ARMS = ("direct", "gateway_off", "pattern", "full", "fault_rule_miss")


def one_request(port, token, arm, i, stream):
    if stream:
        name = "add" if arm == "direct" else "operations__add"
        rpc = message("tools/call", i, name=name, arguments={"left": 13, "right": 29})
        rpc["params"]["_meta"].update({"example.test/mode": "large", "progressToken": "calc"})
    else:
        rpc = lookup(i)
        if arm == "direct":
            rpc["params"]["name"] = "search"
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": rpc["method"],
               "Mcp-Name": rpc["params"]["name"], "Connection": "close"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    start = time.monotonic_ns()
    status = None
    headers_ns = None
    try:
        connection.request("POST", "/mcp", json.dumps(rpc).encode(), headers)
        response = connection.getresponse()
        headers_ns = time.monotonic_ns()
        status = response.status
        body = response.read()
        stop = time.monotonic_ns()
        if status == 200 and stream:
            events = parse_events(body)
            ok = (len(events) == 186 and events[-1]["id"] == i and
                  events[-1]["result"]["structuredContent"] == {"total": 42})
        elif status == 200:
            data = json.loads(body)
            ok = (data["id"] == i and
                  data["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001")
        else:
            ok = False
        size = len(body)
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError):
        ok, size, stop = False, 0, time.monotonic_ns()
    finally:
        connection.close()
    return ok, status, (stop - start) // 1000, (
        (headers_ns - start) // 1000 if headers_ns else None), size


def process_stats(pid):
    if pid is None:
        return None, None
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    stat = Path(f"/proc/{pid}/status").read_text().splitlines()
    hwm = next(int(line.split()[1]) for line in stat if line.startswith("VmHWM:"))
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"), hwm


def measure(port, pid, token, arm, level, count, warmup, latency_stats, stream=False):
    with ThreadPoolExecutor(max_workers=level) as pool:
        list(pool.map(lambda i: one_request(port, token, arm, -i - 1, stream), range(warmup)))
        in_flight = high_water = 0
        lock = threading.Lock()

        def call(i):
            nonlocal in_flight, high_water
            with lock:
                in_flight += 1
                high_water = max(high_water, in_flight)
            try:
                return one_request(port, token, arm, i, stream)
            finally:
                with lock:
                    in_flight -= 1

        cpu_start, _ = process_stats(pid)
        start = time.monotonic_ns()
        results = list(pool.map(call, range(count)))
        elapsed = (time.monotonic_ns() - start) / 1e9
        cpu_end, rss_peak = process_stats(pid)
    success = [x for x in results if x[0]]
    return {
        "arm": arm, "workload": "large_sse" if stream else "json_search",
        "concurrency": level, "observed_client_inflight_max": high_water,
        "connections_attempted": count, "warmup": warmup, "success": len(success),
        "errors": count - len(success),
        "http_503": sum(x[1] == 503 for x in results), "elapsed_s": elapsed,
        "success_rps": len(success) / elapsed,
        "body_mib_s": sum(x[4] for x in success) / (elapsed * 1048576),
        **{f"latency_{key}_us": value for key, value in latency_stats([x[2] for x in success]).items()},
        **{f"headers_{key}_us": value for key, value in latency_stats([x[3] for x in success]).items()},
        "gateway_cpu_s": cpu_end - cpu_start if pid else None,
        "gateway_process_hwm_rss_kib": rss_peak,
    }


def run(binary, root, temp, levels, count, warmup, repeats, latency_stats, smoke):
    rows = []
    config = temp / "perf-security.json"
    policy = json.loads((root / "configs/security.json").read_text(encoding="utf-8"))
    policy.pop("callsPerSecond", None)
    config.write_text(json.dumps(policy), encoding="utf-8")
    faults = temp / "perf-fault.json"
    faults.write_text(json.dumps({"rules": [
        {"id": "miss", "action": "http", "direction": "response", "requestId": "not-a-number", "value": 503}
    ]}), encoding="utf-8")
    token = secrets.token_hex(32)
    with documents_server(DocumentsHandler, backlog=128) as docs, documents_server(StreamFixture, backlog=128) as ops:
        for arm in (("direct", "gateway_off") if smoke else ARMS):
            auth = token if arm in {"pattern", "full"} else None
            env = env_for(faults, "on" if arm == "fault_rule_miss" else "off")
            if auth:
                env.update({"MCPGUARD_SECURITY": arm, "MCPGUARD_POLICY": str(config),
                            "MCPGUARD_TOKEN": auth, "MCPGUARD_BASELINES": str(temp / "perf.db")})
            context = (nullcontext((docs, None)) if arm == "direct" else
                       gateway_process(binary, docs, ops, env=env, include_pid=True))
            with context as (port, pid):
                for level in levels:
                    for repeat in range(1, repeats + 1):
                        result = measure(port, pid, auth, arm, level, count, warmup, latency_stats)
                        rows.append({**result, "repeat": repeat})
                if not smoke and arm in {"direct", "gateway_off"}:
                    for repeat in range(1, repeats + 1):
                        result = measure(ops if arm == "direct" else port, pid, auth, arm, 1, 3, 1,
                                         latency_stats, stream=True)
                        rows.append({**result, "repeat": repeat})
    for record in rows:
        if record["concurrency"] == 1 and record["errors"]:
            raise RuntimeError(f"Serial performance control failed: {record}")
    direct = {(r["workload"], r["concurrency"], r["repeat"]): r for r in rows if r["arm"] == "direct"}
    for row in rows:
        base = direct[row["workload"], row["concurrency"], row["repeat"]]["latency_p50_us"]
        median = row["latency_p50_us"]
        row["p50_overhead_vs_direct_us"] = median - base if median is not None and base is not None else None
    return rows
