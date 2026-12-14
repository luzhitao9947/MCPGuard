"""Paired loopback measurements for U0 and the U1 admission configurations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import hashlib
import http.client
import json
import platform
from pathlib import Path
from statistics import median
import time

from m1 import documents_server, gateway_process
from m2 import StreamFixture
from m4 import lookup as search_message, env_for
from u1_capacity import metrics
from experiment_performance import process_stats
from m6_experiments import latency_stats, write_csv, write_json
from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler

CONFIGS = {
    "u0_original": {},
    "fixed_32": {},
    "capacity_48": {"MCPGUARD_MAX_ACTIVE": "48"},
    "fifo": {"MCPGUARD_MAX_QUEUE": "64", "MCPGUARD_QUEUE_MS": "1000"},
    "isolated_fifo": {"MCPGUARD_MAX_QUEUE": "64", "MCPGUARD_QUEUE_MS": "1000",
                      "MCPGUARD_DOCUMENTS_ACTIVE": "20", "MCPGUARD_OPERATIONS_ACTIVE": "12"},
}


def micros():
    return time.monotonic_ns() // 1000


def request(port, i, workload):
    is_sse = workload == "large_sse"
    if is_sse or workload == "mixed" and i % 5 == 0:
        rpc = message("tools/call", i, name="operations__add", arguments={"left": 13, "right": 29})
    else:
        rpc = search_message(i)
    tool = rpc["params"]["name"]
    if is_sse:
        rpc["params"]["_meta"].update({"example.test/mode": "large", "progressToken": "calc"})
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": rpc["method"],
               "Mcp-Name": tool, "Connection": "close"}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    start = micros()
    status = first_headers = first_event = final_event = queue = upstream = None
    reason = None
    response_size = 0
    success = False
    try:
        conn.request("POST", "/mcp", json.dumps(rpc).encode(), headers)
        response = conn.getresponse()
        first_headers = micros() - start
        status = response.status
        queue = response.getheader("Mcpguard-Queue-Us")
        upstream = response.getheader("Mcpguard-Upstream-Us")
        reason = response.getheader("Mcpguard-Reason")
        if is_sse and status == 200:
            count = 0
            for line in response:
                response_size += len(line)
                if line.startswith(b"data: "):
                    count += 1
                    elapsed = micros() - start
                    if first_event is None:
                        first_event = elapsed
                    event = json.loads(line[6:])
                    if "id" in event:
                        final_event = elapsed
                        success = (event["id"] == i and
                                   event["result"]["structuredContent"]["total"] == 42)
            success = success and count == 186
        else:
            body = response.read()
            response_size = len(body)
            rpc_response = json.loads(body)
            if status == 200 and rpc_response["id"] == i:
                structured = rpc_response["result"]["structuredContent"]
                success = (structured.get("total") == 42 if tool == "operations__add" else
                           structured["hits"][0]["id"] == "DOC-001")
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError):
        reason = reason or "client_transport_or_invalid_reply"
    finally:
        conn.close()
    return {"request": i, "tool": tool, "success": success, "http": status,
            "reason": reason or ("unclassified_503" if status == 503 else None),
            "latency_us": micros() - start, "headers_us": first_headers,
            "sse_first_event_us": first_event, "sse_final_event_us": final_event,
            "queue_us": int(queue) if queue is not None else None,
            "upstream_handles_us": int(upstream) if upstream is not None else None,
            "body_bytes": response_size}


def key_stats(before, after, key):
    return after[key] - before[key] if before is not None else None


def batch(profile, workload, level, repeat, count, port, pid):
    with ThreadPoolExecutor(max_workers=level) as pool:
        warmup = list(pool.map(lambda i: request(port, i + count, workload), range(min(count, 12))))
        if level == 1 and not all(row["success"] for row in warmup):
            raise RuntimeError(f"Serial warmup was unsuccessful: {profile}/{workload}")
        current = profile != "u0_original"
        before = metrics(port) if current else None
        cpu_start, _ = process_stats(pid)
        start = micros()
        results = list(pool.map(lambda i: request(port, i, workload), range(count)))
        duration = (micros() - start) / 1_000_000
        cpu_end, rss = process_stats(pid)
        after = metrics(port) if current else None
    successful = [row for row in results if row["success"]]
    reasons = Counter(row["reason"] for row in results if row["http"] == 503)
    if current and reasons["unclassified_503"]:
        raise RuntimeError(f"Unclassified 503: {profile}/{workload}/{level}")
    if current and any(key_stats(before, after, f'mcpguard_response_reason_total{{reason="{k}"}}') != v
                       for k, v in reasons.items()):
        raise RuntimeError(f"Response and counter mismatch: {profile}/{level}")
    group = {"profile": profile, "workload": workload, "concurrency": level, "repeat": repeat}
    for row in results:
        row.update(group)
    return results, {
        **group, "sent": count, "warmup": len(warmup),
        "admitted": key_stats(before, after, "mcpguard_proxy_admitted_total"),
        "successful": len(successful), "unsuccessful": count - len(successful),
        "http_503": sum(reasons.values()), "http_503_reasons": dict(reasons),
        "goodput_rps": len(successful) / duration,
        "success_body_mib_s": sum(row["body_bytes"] for row in successful) / (duration * 1048576),
        "queue_count": key_stats(before, after, "mcpguard_proxy_queued_total"),
        "backpressure_count": key_stats(before, after, "mcpguard_backpressure_total"),
        "backpressure_us": key_stats(before, after, "mcpguard_backpressure_us_total"),
        "reactor_lag_peak_us": after["mcpguard_reactor_timer_lag_peak_us"] if current else None,
        "process_peak_upstream_requests": after["mcpguard_upstream_requests_peak"] if current else None,
        **{f"all_latency_us_{pct}": value for pct, value in
           latency_stats([row["latency_us"] for row in results]).items()},
        "process_peak_application_buffer_bytes": after["mcpguard_app_buffer_peak_bytes"] if current else None,
        "process_peak_rss_kib": rss, "window_cpu_s": cpu_end - cpu_start,
        **{f"{field}_{percentile}": value
           for field in ("latency_us", "headers_us", "sse_first_event_us",
                         "sse_final_event_us", "queue_us", "upstream_handles_us")
           for percentile, value in latency_stats([row[field] for row in successful
                                                    if row[field] is not None]).items()},
    }


def run(upgraded, baseline, output):
    import tempfile
    rows, summary = [], []
    with tempfile.TemporaryDirectory() as temp, documents_server(DocumentsHandler, backlog=128) as docs, \
            documents_server(StreamFixture, backlog=128) as ops:
        for profile, settings in CONFIGS.items():
            env = {**env_for(Path(temp) / "unused", "off"), "MCPGUARD_METRICS": "on", **settings}
            with gateway_process(baseline if profile == "u0_original" else upgraded,
                                 docs, ops, env=env, include_pid=True) as (port, pid):
                tests = [("search", level, 120) for level in (1, 10, 32, 50, 100)]
                if profile in {"fixed_32", "isolated_fifo"}:
                    tests.append(("mixed", 100, 120))
                if profile in {"u0_original", "fixed_32"}:
                    tests.append(("large_sse", 1, 3))
                for workload, level, count in tests:
                    for repeat in (1, 2):
                        batch_rows, stats = batch(profile, workload, level, repeat, count, port, pid)
                        rows.extend(batch_rows)
                        summary.append(stats)
    output.mkdir(parents=True, exist_ok=False)
    write_csv(output / "performance_v2.csv", summary)
    write_csv(output / "requests.csv", rows)
    evidence = [
        row for row in summary if row["profile"] == "fixed_32" and
        row["concurrency"] == 100 and row["workload"] == "search"
    ]
    assert sum(row["http_503"] for row in evidence) > 0, evidence
    assert all(set(row["http_503_reasons"]) == {"gateway_global_limit"} for row in evidence
               if row["http_503"]), evidence
    write_json(output / "summary.json", {
        "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest(),
        "upgraded_sha256": hashlib.sha256(upgraded.read_bytes()).hexdigest(),
        "environment": {"kernel": platform.release(), "architecture": platform.machine(),
                        "python": platform.python_version()},
        "configs": CONFIGS, "repeats": 2, "windows": len(summary), "observations": len(rows),
        "fixed_default_at_100": evidence, "peak_semantics": "cumulative within each profile process",
        "files_sha256": {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
                         for name in ("performance_v2.csv", "requests.csv")},
    })
    print(f"{len(rows)} wire observations, {len(summary)} windows, {output}")
    for profile in CONFIGS:
        chosen = [r for r in summary if r["profile"] == profile and r["workload"] == "search"
                  and r["concurrency"] == 100]
        print(profile, "successes", [r["successful"] for r in chosen], "503",
              [r["http_503_reasons"] for r in chosen], "median successful latency us",
              median([r["latency_us_p50"] for r in chosen]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=lambda s: Path(s).resolve(strict=True))
    parser.add_argument("--baseline", type=lambda s: Path(s).resolve(strict=True), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.baseline.is_file() or not args.binary.is_file():
        parser.error("both gateway binaries must be files")
    if args.output.exists():
        parser.error("--output must be a new directory")
    run(args.binary, args.baseline, args.output)
