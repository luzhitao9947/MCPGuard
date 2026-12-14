"""Measure two loopback upstreams with paced SSE, downstream cancellation and early EOF."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import sys
import time

from agents.deterministic import VERSION, exchange, message
from servers.operations import OperationsHandler
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import ROOT, digest, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics


class PacedOperations(OperationsHandler):
    def do_POST(self):
        request = self.read_mcp_request() if self.path == "/mcp" else None
        if request is None:
            return
        meta = request["params"]["_meta"]
        if request["method"] != "tools/call" or "example.test/soak" not in meta:
            self.fixture_reply(request["id"], request["method"], request["params"])
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for sequence in range(1, 5):
                self.event({"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": "trial", "progress": sequence}})
                time.sleep(0.025)
                if meta["example.test/soak"] == "upstream_eof":
                    return
            self.event({"jsonrpc": "2.0", "id": request["id"], "result": {
                "resultType": "complete", "content": [], "structuredContent": {"total": 42}}})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def event(self, payload):
        self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")


def stream(port, identity, mode):
    rpc = message("tools/call", identity, name="operations__add", arguments={"left": 13, "right": 29})
    rpc["params"]["_meta"].update({"progressToken": "trial", "example.test/soak": mode})
    started = time.monotonic_ns()
    progress, complete, interrupted = 0, False, False
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        conn.request("POST", "/mcp", json.dumps(rpc), {"Accept": "application/json, text/event-stream",
            "Content-Type": "application/json", "Mcp-Method": "tools/call", "Mcp-Name": "operations__add",
            "MCP-Protocol-Version": VERSION, "Authorization": "Bearer " + TOKEN, "Connection": "close"})
        with closing(conn.getresponse()) as reply:
            assert reply.status == 200 and reply.getheader("Content-Type").startswith("text/event-stream")
            version = reply.getheader("Mcpguard-Config-Version")
            if mode == "upstream_eof":
                # Full read checks the end of the HTTP chunked transfer. readline can return EOF
                # without retaining the invalid final chunk as a distinct measurement.
                try:
                    lines = reply.read().splitlines()
                except IncompleteRead as error:
                    interrupted = True
                    lines = error.partial.splitlines()
            else:
                lines = iter(reply.readline, b"")
            try:
                for line in lines:
                    if not line.startswith(b"data: "):
                        continue
                    item = json.loads(line[6:])
                    if item.get("method") == "notifications/progress":
                        progress += 1
                        if mode == "client_cancel":
                            break
                        if mode == "slow_read":
                            time.sleep(0.04)
                    elif item.get("id") == identity:
                        complete = item.get("result", {}).get("structuredContent", {}).get("total") == 42
            except (IncompleteRead, ConnectionResetError):
                interrupted = True
    return {"identity": identity, "mode": mode, "status": 200, "progress": progress, "complete": complete,
            "interrupted_wire": interrupted, "config_version": version, "elapsed_us": (time.monotonic_ns() - started) // 1000}


def document(port, identity):
    started = time.monotonic_ns()
    status, reply = exchange(port, message("tools/call", identity, name="documents__search", arguments={"query": "闸门"}),
                             {"Authorization": "Bearer " + TOKEN}, timeout=4)
    hit = reply.get("result", {}).get("structuredContent", {}).get("hits", [])
    return {"identity": identity, "mode": "document", "status": status, "progress": 0,
            "complete": status == 200 and bool(hit), "interrupted_wire": False,
            "elapsed_us": (time.monotonic_ns() - started) // 1000}


def run(binary, output, seconds):
    output.mkdir()
    rows, health = [], []
    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on"}
    with documents_server() as docs, documents_server(PacedOperations) as ops, \
            gateway_process(str(binary), docs, ops, env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(5) as pool:
        started = time.monotonic()
        turn = 0
        before = resource_sample(pid)
        while time.monotonic() - started < seconds:
            turn += 1
            jobs = [pool.submit(stream, port, f"{mode}-{turn}", mode) for mode in ("slow_read", "client_cancel", "upstream_eof")]
            jobs.extend(pool.submit(document, port, f"doc-{turn}-{i}") for i in range(2))
            mid = metrics(port)
            rows.extend(job.result() for job in jobs)
            current = resource_sample(pid)
            health.append({"turn": turn, "elapsed_s": time.monotonic() - started, **current,
                "active_during_dispatch": mid["mcpguard_proxy_active_requests"],
                "active_peak": mid["mcpguard_proxy_active_peak"], "upstream_peak": mid["mcpguard_upstream_requests_peak"],
                "reactor_lag_peak_us": mid["mcpguard_reactor_timer_lag_peak_us"],
                "downstream_cancellations": mid["mcpguard_proxy_cancelled_total"]})
        final_health = metrics(port)
        after = resource_sample(pid)
    write_csv(output / "requests.csv", rows)
    write_csv(output / "health.csv", health)
    report = {"turns": turn, "requests": len(rows), "duration_s": health[-1]["elapsed_s"],
              "counts": {mode: sum(row["mode"] == mode and row["complete"] == expected for row in rows)
                         for mode, expected in (("slow_read", True), ("client_cancel", False), ("upstream_eof", False), ("document", True))},
              "eof_wire_interrupted": sum(row["mode"] == "upstream_eof" and row["interrupted_wire"] for row in rows),
              "begin": before, "end": after, "metrics_end": final_health}
    (output / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "sha256": {path.name: digest(path) for path in sorted(output.iterdir())}}, indent=2), encoding="utf-8")
    assert report["counts"] == {"slow_read": turn, "client_cancel": turn, "upstream_eof": turn, "document": turn * 2}, report
    assert all(row["progress"] == 1 for row in rows if row["mode"] in ("client_cancel", "upstream_eof"))
    assert report["eof_wire_interrupted"] == turn
    assert final_health["mcpguard_proxy_cancelled_total"] >= turn
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=int, choices=range(5, 1801), default=120, metavar="SECONDS")
    args = parser.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output.resolve(), args.seconds)))
