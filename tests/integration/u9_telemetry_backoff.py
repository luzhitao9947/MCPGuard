"""Measure bounded loopback export attempts and recovery under fixed offered traffic."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from statistics import quantiles
import tempfile
from threading import Thread
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from agents.deterministic import exchange, message
from tools.v2_stream_experiment import digest, process_sample


class Collector(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/traces" and data["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.server.arrivals.append(time.monotonic())
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def start_collector(server, stack):
    server.server_activate()
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    stack.callback(thread.join, 2)
    stack.callback(server.shutdown)


def metrics(port):
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
        conn.request("GET", "/metrics", headers={"Authorization": "Bearer " + TOKEN})
        reply = conn.getresponse()
        assert reply.status == 200
        return {name: int(value) for name, value in (line.rsplit(" ", 1) for line in reply.read().decode().splitlines())}


def measure(binary, directory):
    with ExitStack() as stack:
        upstream = stack.enter_context(documents_server())
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Collector, bind_and_activate=False))
        server.server_bind()
        server.arrivals = []
        audit = directory / "gateway.jsonl"
        env = {**env_for("", "off"), "MCPGUARD_OTLP_PORT": str(server.server_port), "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(audit)}
        port, pid = stack.enter_context(gateway_process(str(binary), upstream, env=env, include_pid=True))
        initial = process_sample(pid)
        start = time.monotonic()
        samples = []
        def traffic(first, last):
            for i in range(first, last):
                pause = start + i * 0.04 - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
                sent = time.monotonic()
                status, _ = exchange(port, message("tools/call", str(i), name="documents__search", arguments={"query": "闸门"}),
                    {"Authorization": "Bearer " + TOKEN}, timeout=4)
                assert status == 200
                samples.append({"elapsed_s": sent - start, "request_ms": (time.monotonic() - sent) * 1000})
        traffic(0, 95)
        outage = metrics(port)
        offline_process = process_sample(pid)
        became_available = time.monotonic()
        start_collector(server, stack)
        traffic(95, 165)
        recovered = metrics(port)
        assert server.arrivals, "Collector received no batches after restart"
        spool = {"outage": outage, "recovered": recovered, "requests": samples, "cpu_ticks_outage": offline_process["cpu_ticks"] - initial["cpu_ticks"],
                 "outage_duration_s": became_available - start, "first_export_after_recovery_s": server.arrivals[0] - became_available,
                 "outage_p95_ms": quantiles([item["request_ms"] for item in samples[:95]], n=20)[-1], "gateway_sha256": digest(binary)}
    seen = sum(json.loads(line)["event"] == "mcp.gateway.receive" for line in audit.read_text(encoding="utf-8").splitlines())
    assert seen == len(samples), (seen, len(samples))
    spool["audit_requests"] = seen
    return spool


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--baseline", type=Path)
    cli.add_argument("--output", type=Path)
    options = cli.parse_args()
    with tempfile.TemporaryDirectory() as temporary:
        root = options.output.resolve() if options.output else Path(temporary) / "result"
        root.mkdir()
        reports = {}
        for name, binary in (("before", options.baseline), ("after", options.gateway)):
            if binary is not None:
                directory = root / name
                directory.mkdir()
                reports[name] = measure(binary, directory)
        after = reports["after"]
        outage = after["outage"]
        count = outage["mcpguard_telemetry_export_failure_total"]
        assert 1 <= count <= 10 and outage["mcpguard_telemetry_backoff_spans_dropped_total"] > 0, outage
        assert outage['mcpguard_telemetry_export_error_total{reason="transport"}'] == count
        assert after["recovered"]["mcpguard_telemetry_export_spans_delivered_total"] > 0
        if "before" in reports:
            assert count < reports["before"]["outage"]["mcpguard_telemetry_export_failure_total"]
        (root / "comparison.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
        (root / "manifest.json").write_text(json.dumps({"sha256": {path.relative_to(root).as_posix(): digest(path)
            for path in sorted(root.rglob("*")) if path.is_file()}, "runner_sha256": digest(Path(__file__))}, indent=2), encoding="utf-8")
        for name, report in reports.items():
            print(name, report["outage"]["mcpguard_telemetry_export_failure_total"], report["cpu_ticks_outage"],
                  round(report["outage_p95_ms"], 3), round(report["first_export_after_recovery_s"], 3), report["audit_requests"])
