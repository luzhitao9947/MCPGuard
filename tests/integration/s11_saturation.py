"""Run a bounded fixed-arrival loopback load with durable checkpoints."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import csv
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
from queue import SimpleQueue
import shutil
from statistics import quantiles
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from time import monotonic_ns, sleep

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from m4 import env_for
from s4_open_loop import Fast, Slow
from s2_principals import write
from tools.v2_soak import resource_sample
from tools.v2_stream_soak import PacedOperations
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


CLIENTS = 24
MIX = ("slow", "fast", "fast", "slow", "fast", "catalog", "slow", "fast", "fast", "slow")
FIELDS = ("index", "kind", "status", "client_state", "schedule_lag_us", "result_us", "stream_progress")
TELEMETRY_PENDING = ("mcpguard_telemetry_spool_pending", "mcpguard_telemetry_queue_depth",
                     "mcpguard_telemetry_spool_staging_spans")


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        spans = json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        with self.server.lock:
            accepted = self.server.available
            self.server.totals["confirmed_spans" if accepted else "refused_spans"] += len(spans)
            self.server.totals["confirmed_batches" if accepted else "refused_batches"] += 1
            self.server.totals["total_bytes"] += len(body)
            self.server.wire_hash.update(sha256(body).digest())
        self.send_response(200 if accepted else 503)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


class StreamingFast(PacedOperations, Fast):
    pass


def cancel_stream(port, rpc):
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION,
               "Mcp-Method": "tools/call", "Mcp-Name": "operations__add"}
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
        connection.request("POST", "/mcp", json.dumps(rpc), headers)
        with closing(connection.getresponse()) as response:
            if response.status != 200:
                body = json.loads(response.read())
                return response.status, "answered" if body.get("id") == rpc["id"] else "unexpected_id", 0
            if response.getheader("Content-Type", "").startswith("text/event-stream"):
                while line := response.readline():
                    if line.startswith(b"data: "):
                        event = json.loads(line[6:])
                        if event.get("method") == "notifications/progress":
                            return response.status, "cancel_after_progress", 1
                        break
            return response.status, "invalid_stream", 0


def checkpoint(output, state):
    pending = output / "checkpoint.part.json"
    write(pending, state)
    pending.replace(output / "checkpoint.json")


def run(binary, output, seconds, rate, spool, mix):
    totals, recent = Counter(), []
    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on",
           "MCPGUARD_MAX_ACTIVE": "5", "MCPGUARD_MAX_QUEUE": "16", "MCPGUARD_QUEUE_MS": "350",
           "MCPGUARD_DEADLINE_MS": "650", "MCPGUARD_DOCUMENTS_ACTIVE": "1", "MCPGUARD_OPERATIONS_ACTIVE": "4",
           "MCPGUARD_QUEUE_POLICY": "disjoint", "MCPGUARD_OTLP_SPOOL_PROFILE": "diagnostic"}
    checkpoint(output, {"terminal": "starting", "offered": 0, "rate": rate, "target_seconds": seconds})
    with ExitStack() as stack:
        left = stack.enter_context(documents_server(Slow))
        right = stack.enter_context(documents_server(StreamingFast if "stream" in mix or "stream_cancel" in mix else Fast))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.totals, collector.lock, collector.wire_hash = True, Counter(), Lock(), sha256()
        start_collector(collector, stack)
        env["MCPGUARD_OTLP_PORT"] = str(collector.server_port)
        env["MCPGUARD_OTLP_SPOOL"] = str(spool)
        evidence = {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
                    "runner_sha256": digest(Path(__file__)), "platform": platform.platform(), "rate": rate,
                    "duration_seconds": seconds, "clock": "monotonic", "client_parallelism": CLIENTS,
                    "mix": mix, "upstream_ports": [left, right],
                    "settings": {key: value for key, value in env.items() if key.startswith("MCPGUARD_") and key != "MCPGUARD_TOKEN"}}
        write(output / "experiment.json", evidence)
        port, pid = stack.enter_context(gateway_process(str(binary), left, right, env=env, include_pid=True))
        pool = stack.enter_context(ThreadPoolExecutor(CLIENTS))
        file = stack.enter_context((output / "requests.csv").open("x", newline="", encoding="utf-8"))
        rows = csv.writer(file)
        rows.writerow(FIELDS)
        done = SimpleQueue()
        slots = BoundedSemaphore(CLIENTS)

        def send(index, kind, planned):
            sent = monotonic_ns()
            if kind == "ping":
                rpc = message("ping", index)
            elif kind == "catalog":
                rpc = message("tools/list", index)
            elif kind == "slow":
                rpc = message("tools/call", index, name="documents__search", arguments={"query": "fixture"})
            else:
                rpc = message("tools/call", index, name="operations__add", arguments={"left": 1, "right": 2})
            if kind in {"stream", "stream_cancel"}:
                rpc["params"]["arguments"] = {"left": 13, "right": 29}
                rpc["params"]["_meta"].update({"progressToken": "trial", "example.test/soak": "slow_read"})
            client_state = "answered"
            status = None
            progress = 0
            try:
                if kind == "stream_cancel":
                    status, client_state, progress = cancel_stream(port, rpc)
                    return
                status, body = exchange(port, rpc, {"Authorization": "Bearer " + TOKEN}, timeout=2)
                if kind == "stream" and status == 200 and isinstance(body, bytes):
                    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: ")]
                    progress = sum(event.get("method") == "notifications/progress" for event in events)
                    if progress != 4 or not any(event.get("id") == index and
                            event.get("result", {}).get("structuredContent", {}).get("total") == 42 for event in events):
                        client_state = "invalid_stream"
                elif not isinstance(body, dict) or body.get("id") != index:
                    client_state = "unexpected_id"
            except (HTTPException, OSError, ValueError):
                client_state = "transport_error"
            finally:
                done.put((index, kind, status, client_state, (sent - planned) // 1000, (monotonic_ns() - sent) // 1000, progress))
                slots.release()

        def record(row):
            rows.writerow(row)
            _, kind, status, outcome, _, elapsed, _ = row
            totals[f"{kind}:{status if outcome == 'answered' else outcome}"] += 1
            if elapsed is not None:
                recent.append(elapsed)

        def save_checkpoint(outcome, offered):
            with collector.lock:
                received = dict(collector.totals)
                wire_digest = collector.wire_hash.hexdigest()
            report = {"terminal": outcome, "offered": offered, "recorded": sum(totals.values()), "counts": dict(totals),
                      "elapsed_s": (monotonic_ns() - start) / 1e9, "resources": resource_sample(pid),
                      "collector": received, "collector_digest_chain_sha256": wire_digest, "gateway_metrics": metrics(port)}
            if len(recent) > 1:
                report["last_checkpoint_p95_us"] = quantiles(recent, n=100, method="inclusive")[94]
            recent.clear()
            file.flush()
            os.fsync(file.fileno())
            checkpoint(output, report)
            with (output / "periodic.jsonl").open("a", encoding="utf-8") as history:
                history.write(json.dumps(report, separators=(",", ":")) + "\n")
            print(json.dumps({"status": outcome, "offered": offered, "recorded": report["recorded"]}), flush=True)
            return report

        start = monotonic_ns()
        count = rate * seconds
        interval = max(rate, min(rate * 10, count // 2))
        for index in range(count):
            planned = start + index * 1_000_000_000 // rate
            wait_ns = planned - monotonic_ns()
            if wait_ns > 0:
                sleep(wait_ns / 1e9)
            if index in (count // 4, (count * 3) // 4):
                with collector.lock:
                    collector.available = index != count // 4
            while not done.empty():
                record(done.get_nowait())
            kind = mix[index % len(mix)]
            if monotonic_ns() - planned > 2 * 1_000_000_000 // rate:
                record((index, kind, None, "schedule_miss", None, None, 0))
            elif slots.acquire(blocking=False):
                pool.submit(send, index, kind, planned)
            else:
                record((index, kind, None, "capacity_miss", None, None, 0))
            if (index + 1) % interval == 0:
                save_checkpoint("running", index + 1)
        pool.shutdown(wait=True)
        while not done.empty():
            record(done.get_nowait())
        deadline = monotonic_ns() + 36_000_000_000
        while monotonic_ns() < deadline:
            current = metrics(port)
            if all(not current[key] for key in TELEMETRY_PENDING):
                break
            sleep(.05)
        assert sum(totals.values()) == count and not any(key.endswith(("unexpected_id", "invalid_stream")) for key in totals)
        if "stream" in mix:
            assert totals["stream:200"], "No successful MCP stream"
        report = save_checkpoint("draining", count)
        if "stream_cancel" in mix:
            assert totals["stream_cancel:cancel_after_progress"] and report["gateway_metrics"]["mcpguard_proxy_cancelled_total"]
        assert report["collector"].get("refused_batches", 0) > 0
        assert report["collector"].get("confirmed_batches", 0) > 0
        assert not any(report["gateway_metrics"][key] for key in TELEMETRY_PENDING)
    report["terminal"] = "completed"
    shutil.copyfile(spool, output / "spool.sqlite")
    write(output / "report.json", report)
    checkpoint(output, report)
    write(output / "manifest.json", {**evidence, "sha256": {item.name: digest(item) for item in output.iterdir() if item.is_file()}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--rate", type=int, default=144)
    parser.add_argument("--catalog-control", action="store_true", help="replace catalog offers with local ping")
    parser.add_argument("--stream-mix", action="store_true", help="replace one fast offer in ten with a paced MCP stream")
    parser.add_argument("--cancel-mix", action="store_true", help="also replace one fast offer with cancellation after SSE progress")
    args = parser.parse_args()
    if not (8 <= args.seconds <= 28800 and 12 <= args.rate <= 240):
        parser.error("duration must be 8–28800 seconds and rate 12–240 requests per second")
    output = args.output.resolve()
    output.mkdir()
    try:
        mix = tuple("ping" if kind == "catalog" and args.catalog_control else kind for kind in MIX)
        if args.stream_mix or args.cancel_mix:
            mix = mix[:1] + ("stream",) + mix[2:]
        if args.cancel_mix:
            mix = mix[:4] + ("stream_cancel",) + mix[5:]
        with TemporaryDirectory(prefix="s11-spool-") as native:
            run(args.gateway.resolve(strict=True), output, args.seconds, args.rate, Path(native) / "spool.sqlite", mix)
    except BaseException as error:
        previous = json.loads((output / "checkpoint.json").read_text())
        checkpoint(output, {**previous, "terminal": "failed", "failure": type(error).__name__, "reason": str(error)})
        raise
