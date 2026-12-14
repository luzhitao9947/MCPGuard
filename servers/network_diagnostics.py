"""Loopback MCP services for registered-node logs, metrics, and active measurements."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import stat
from threading import BoundedSemaphore
import time

from .documents import DocumentsHandler


TOOLS = {"logs": "read", "metrics": "sample", "active": "probe"}
LIMIT = 65536
TEST_PAYLOAD = b"x" * LIMIT
COUNTERS = ("mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
            "mcpguard_upstream_requests", "mcpguard_reactor_timer_lag_peak_us")


class DiagnosticServer(ThreadingHTTPServer):
    def __init__(self, port, role, node, *, target=None, log=None, provenance="fixture", token=None, http_measure=False):
        super().__init__(("127.0.0.1", port), DiagnosticHandler)
        self.role, self.node, self.target, self.log, self.provenance, self.token = role, node, target, log, provenance, token
        self.capacity = BoundedSemaphore(8)
        self.http_measure = http_measure

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.capacity.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.capacity.release()

    def run_tool(self):
        if self.role == "logs":
            return self.read_records()
        if self.role == "metrics":
            return self.live_metrics()
        return self.measure_tcp()

    def read_records(self):
        descriptor = os.open(self.log, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("Expected a regular log file")
            payload = source.read(LIMIT + 1)
        if len(payload) > LIMIT:
            raise ValueError("Log too large")
        events = json.loads(payload)
        if not isinstance(events, list) or len(events) > 32:
            raise ValueError("Invalid log envelope")
        entries = [{"severity": event["severity"], "message": event["message"]}
                   for event in events if isinstance(event, dict) and event.get("node") == self.node
                   and event.get("severity") in ("info", "warning", "error")
                   and isinstance(event.get("message"), str) and len(event["message"]) <= 256]
        return {"node": self.node, "provenance": self.provenance, "entries": entries}

    def live_metrics(self):
        connection = HTTPConnection("127.0.0.1", self.target, timeout=1)
        try:
            headers = {"Authorization": "Bearer " + self.token} if self.token else {}
            connection.request("GET", "/metrics", headers=headers)
            reply = connection.getresponse()
            if reply.status != 200:
                raise ValueError("Metrics request rejected")
            wire = reply.read(LIMIT + 1)
        finally:
            connection.close()
        if len(wire) > LIMIT:
            raise ValueError("Metrics response too large")
        values = {}
        for line in wire.decode("ascii").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in COUNTERS:
                values[parts[0]] = int(parts[1])
        if values.keys() != set(COUNTERS):
            raise ValueError("Incomplete gateway metrics")
        return {"node": self.node, "provenance": "observed", "metrics": values,
                "observed_at_ms": time.time_ns() // 1_000_000}

    def measure_tcp(self):
        started = time.monotonic_ns()
        outcome = "connected"
        try:
            with socket.create_connection(("127.0.0.1", self.target), timeout=1):
                pass
        except TimeoutError:
            outcome = "timeout"
        except OSError:
            outcome = "unreachable"
        result = {"node": self.node, "provenance": "observed", "tcp_status": outcome,
                  "elapsed_us": (time.monotonic_ns() - started) // 1000,
                  "observed_at_ms": time.time_ns() // 1_000_000}
        if self.http_measure and outcome == "connected":
            try:
                _, result["http_latency_us"] = self.read_fixture("/health", 0)
                size, elapsed = self.read_fixture("/payload", LIMIT)
                result["transfer_bytes"] = size
                result["transfer_us"] = elapsed
            except (OSError, ValueError, HTTPException):
                result["http_status"] = "unavailable"
        return result

    def read_fixture(self, path, expected_size):
        connection = HTTPConnection("127.0.0.1", self.target, timeout=1)
        started = time.monotonic_ns()
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Fixture HTTP request failed")
            body = response.read(expected_size + 1)
            if len(body) != expected_size:
                raise ValueError("Unexpected measurement response size")
            return len(body), (time.monotonic_ns() - started) // 1000
        finally:
            connection.close()


class DiagnosticHandler(DocumentsHandler):
    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is None:
            return
        with self.trace_mcp(request):
            self.execute(request)

    def execute(self, request):
        request_id, method, params = request["id"], request["method"], request["params"]
        tool = TOOLS[self.server.role]
        if method == "tools/list":
            self.reply(request_id, result={"tools": [{
                "name": tool, "description": "Read diagnostic observations for the configured experiment node",
                "inputSchema": {"type": "object", "properties": {"node": {"type": "string", "maxLength": 48}},
                                "required": ["node"], "additionalProperties": False}}],
                "cacheScope": "private", "ttlMs": 0})
            return
        if method != "tools/call" or params.get("name") != tool or self.headers.get("Mcp-Name") != tool:
            self.reply(request_id, error={"code": -32601, "message": "Unknown diagnostic tool"}, status=404)
            return
        if params.get("arguments") != {"node": self.server.node}:
            self.reply(request_id, error={"code": -32602, "message": "Node outside configured scope"}, status=403)
            return
        try:
            with self.trace_tool(tool):
                result = self.server.run_tool()
        except (OSError, ValueError, HTTPException):
            self.reply(request_id, error={"code": -32603, "message": "Diagnostic observation unavailable"}, status=503)
            return
        self.reply(request_id, result={"content": [], "structuredContent": result})


class MeasurementHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/health":
            body = b""
        elif self.path == "/payload":
            body = TEST_PAYLOAD
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(body)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=(*TOOLS, "measurement"))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--node")
    parser.add_argument("--http-measure", action="store_true")
    parser.add_argument("--target", type=int)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--provenance", choices=("fixture", "recorded"), default="fixture")
    args = parser.parse_args()
    if args.role == "measurement":
        with ThreadingHTTPServer(("127.0.0.1", args.port), MeasurementHandler) as fixture:
            print(f"measurement listening on {fixture.server_port}", flush=True)
            fixture.serve_forever()
        return
    if not args.node or not 0 < len(args.node) <= 48 or not args.node.isascii() or not args.node.replace("_", "").isalnum():
        parser.error("Invalid registered node identifier")
    if args.role == "logs" and not args.log or args.role != "logs" and not 0 < (args.target or 0) <= 65535:
        parser.error("Specify a log file or a registered loopback target port for this role")
    with DiagnosticServer(args.port, args.role, args.node, target=args.target, log=args.log,
                          provenance=args.provenance, token=os.environ.get("MCPGUARD_METRICS_BEARER"),
                          http_measure=args.http_measure) as server:
        print(f"{args.role} listening on {server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
