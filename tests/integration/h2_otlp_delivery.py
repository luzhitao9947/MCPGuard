"""Measure cross-process trace recovery and the loopback cost of OTLP connection policy."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import random
import re
import select
from statistics import median, quantiles
import subprocess
import sys
import time
from uuid import uuid4

from h2_telemetry_retention import Peer, wait
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message
from servers.telemetry import parse, span
from tools.v2_stream_experiment import digest, process_sample, write_csv

SEED = 2843916
PREFIX = "mcpguard_telemetry_"


class Receiver(Collector):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def do_POST(self):
        assert self.path == "/v1/traces"
        resources = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["resourceSpans"]
        source = resources[0]["resource"]["attributes"][0]["value"]["stringValue"]
        spans = resources[0]["scopeSpans"][0]["spans"]
        assert source in ("mcpguard", "independent-mcp-peer") and spans
        accepted = source != "mcpguard" or self.server.available
        self.server.rows.append({"source": source, "status": 200 if accepted else 503,
                                 "port": self.client_address[1], "at_ns": time.monotonic_ns(), "spans": spans})
        self.send_response(200 if accepted else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def collector(stack):
    receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
    receiver.server_bind()
    receiver.available, receiver.rows = True, []
    start_collector(receiver, stack)
    return receiver


def upstream_process(stack, receiver, directory):
    env = {**env_for("", "off"), "MCPGUARD_PY_TRACE_LOG": str(directory / "peer.jsonl")}
    peer = stack.enter_context(subprocess.Popen(
        [sys.executable, "-B", __file__, "--peer", str(receiver.server_port)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True))
    def stop():
        peer.terminate()
        peer.wait(timeout=5)
    stack.callback(stop)
    assert select.select([peer.stdout], [], [], 10)[0], "Upstream did not report its port"
    ready = re.fullmatch(r"(\d+)\n", peer.stdout.readline())
    assert ready, "Upstream startup failed"
    return int(ready[1])


def run_peer(receiver_port):
    class IndependentPeer(Peer):
        def dispatch(self, request):
            parent = self.headers["traceparent"]
            assert parse(parent) and parent == request["params"]["_meta"]["traceparent"]
            started = time.time_ns()
            with span("test.peer.request", parent) as current:
                super().dispatch(request)
            data = {"traceId": current.trace_id, "spanId": current.span_id, "parentSpanId": parse(parent)[1],
                    "name": "test.peer.request", "startTimeUnixNano": str(started), "endTimeUnixNano": str(time.time_ns())}
            envelope = {"resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "independent-mcp-peer"}}]},
                "scopeSpans": [{"scope": {"name": "test.peer"}, "spans": [data]}],
            }]}
            with closing(HTTPConnection("127.0.0.1", receiver_port, timeout=2)) as http:
                http.request("POST", "/v1/traces", json.dumps(envelope), {"Content-Type": "application/json"})
                reply = http.getresponse()
                assert reply.status == 200
                reply.read()

    with documents_server(IndependentPeer) as port:
        print(port, flush=True)
        sys.stdin.read()


def call(port, query, expected):
    identity = uuid4().hex
    before = time.monotonic_ns()
    status, reply = exchange(port, message("tools/call", identity, name="documents__search", arguments={"query": query}),
        {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{identity}-1234567890abcdef-01"})
    assert (status, reply["id"]) == (expected, identity)
    return {"trace_id": identity, "elapsed_ms": (time.monotonic_ns() - before) / 1e6, "status": status}


def settings(receiver, trace):
    return {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
            "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_TRACE_LOG": str(trace),
            "MCPGUARD_OTLP_RETENTION": "fault-trace"}


def read_log(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def run_trace(binary, directory):
    directory.mkdir()
    audit = directory / "gateway.jsonl"
    with ExitStack() as stack:
        receiver = collector(stack)
        upstream = upstream_process(stack, receiver, directory)
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=settings(receiver, audit), include_pid=True))
        assert receiver.rows == []
        healthy = [call(port, "闸门", 200) for _ in range(4)]
        wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"] >= 16)
        receiver.available = False
        for failure in range(1, 4):
            until = time.monotonic() + 4
            while metrics(port)[PREFIX + "export_failure_total"] < failure:
                assert time.monotonic() < until
                call(port, "fixture-busy", 503)
                time.sleep(0.025)
        outage = [call(port, "fixture-busy", 503) for _ in range(8)]
        wait(lambda: metrics(port)[PREFIX + "critical_pending"] > 0)
        restored_ns = time.monotonic_ns()
        receiver.available = True
        wait(lambda: metrics(port)[PREFIX + "context_retained_total"] > 0 and
                     metrics(port)[PREFIX + "critical_pending"] == 0)
        before_recovery = metrics(port)[PREFIX + "export_spans_delivered_total"]
        recovered = [call(port, "闸门", 200) for _ in range(4)]
        wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"] >= before_recovery + 16)
        expected_peers = {case["trace_id"] for case in healthy + outage + recovered}
        wait(lambda: expected_peers <= {
            span["traceId"] for batch in receiver.rows if batch["source"] == "independent-mcp-peer"
            for span in batch["spans"]})
        health = metrics(port)
    save(directory / "collector.json", receiver.rows)
    exported = [(s["traceId"], s["spanId"]) for batch in receiver.rows if batch["status"] == 200 for s in batch["spans"]]
    counts = Counter(exported)
    assert max(counts.values()) == 1
    local, peers = read_log(audit), [row for row in read_log(directory / "peer.jsonl") if row["event"] == "test.peer.request"]
    outcomes = []
    for phase, cases in (("healthy", healthy), ("outage", outage), ("recovered", recovered)):
        for case in cases:
            identity = case["trace_id"]
            peer, = [row for row in peers if row["trace_id"] == identity]
            observed = [row for row in local if row["trace_id"] == identity]
            assert peer["parent_span_id"] in {row["span_id"] for row in observed}
            confirmed = sum(counts[(identity, row["span_id"])] for row in observed)
            peer_delivered = counts[(identity, peer["span_id"])] == 1
            assert peer_delivered
            outcomes.append({**case, "phase": phase, "gateway_expected": len(observed), "gateway_confirmed": confirmed,
                             "peer_confirmed": peer_delivered, "complete": confirmed == len(observed)})
    summary = {phase: sum(row["complete"] for row in outcomes if row["phase"] == phase)
               for phase in ("healthy", "outage", "recovered")}
    save(directory / "traces.json", outcomes)
    save(directory / "report.json", {"complete": summary, "health": health, "restore_ns": restored_ns,
                                     "duplicates": len(exported) - len(counts), "gateway_pid": pid, "peer_process": True})
    assert summary["healthy"] == summary["recovered"] == 4 and summary["outage"] > 0
    return summary


def cost_window(binary, upstream, directory):
    directory.mkdir()
    audit = directory / "gateway.jsonl"
    with ExitStack() as stack:
        receiver = collector(stack)
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=settings(receiver, audit), include_pid=True))
        for _ in range(10):
            call(port, "闸门", 200)
        wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"] == 40)
        start, before = time.monotonic_ns(), process_sample(pid)
        calls = [call(port, "闸门", 200) for _ in range(150)]
        wait(lambda: metrics(port)[PREFIX + "export_spans_delivered_total"] == 640)
        end, after = time.monotonic_ns(), process_sample(pid)
        health = metrics(port)
    identities = {row["trace_id"] for row in calls}
    batches = [row for row in receiver.rows if any(span["traceId"] in identities for span in row["spans"])]
    assert sum(len(row["spans"]) for row in batches) == 600
    assert health[PREFIX + "export_failure_total"] == health[PREFIX + "dropped_total"] == 0
    write_csv(directory / "requests.csv", calls)
    save(directory / "collector.json", batches)
    delays = [row["elapsed_ms"] for row in calls]
    return {"p50_ms": median(delays), "p95_ms": quantiles(delays, n=20, method="inclusive")[-1],
            "batches": len(batches), "connections": len({row["port"] for row in batches}),
            "cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"], "peak_rss_kib": after["peak_rss_kib"],
            "last_batch_ms": (batches[-1]["at_ns"] - start) / 1e6, "drained_ms": (end - start) / 1e6}


def run_cost(binaries, directory):
    directory.mkdir()
    windows = []
    generator = random.Random(SEED)
    with documents_server() as upstream:
        for round_number in range(4):
            for mode in generator.sample(list(binaries), len(binaries)):
                window = cost_window(binaries[mode], upstream, directory / f"{round_number}-{mode}")
                windows.append({"round": round_number, "mode": mode, **window})
                assert (window["connections"] == window["batches"]) == (mode == "close")
    write_csv(directory / "windows.csv", windows)
    return windows


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--peer", type=int)
    cli.add_argument("--gateway", type=Path)
    cli.add_argument("--close", type=Path)
    cli.add_argument("--reuse", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    if args.peer:
        run_peer(args.peer)
    else:
        binaries = {"cross_process": args.gateway, "close": args.close, "reuse": args.reuse}
        args.output.mkdir()
        summary = {"trace": run_trace(args.gateway, args.output / "cross-process"),
                   "cost": run_cost({"close": args.close, "reuse": args.reuse}, args.output / "cost")}
        save(args.output / "report.json", summary)
        save(args.output / "manifest.json", {"binaries": {key: digest(path) for key, path in binaries.items()},
            "runner_sha256": digest(Path(__file__)), "platform": platform.platform(), "seed": SEED,
            "sha256": {path.relative_to(args.output).as_posix(): digest(path)
                       for path in sorted(args.output.rglob("*")) if path.is_file()}})
        print(json.dumps(summary))
