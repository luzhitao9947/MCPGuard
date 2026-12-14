"""Exercise trace propagation, bounded export, and the OTLP envelope on loopback."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time

from m1 import documents_server, gateway_process
from m2 import operation, parse_events
from m4 import EventOperations, lookup
from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler
from tools.trace_report import summarize


SAMPLED = "11111111111111111111111111111111"
UNSAMPLED = "33333333333333333333333333333333"
FIXTURE_SECRET = "trace-test-secret-value-do-not-record"


class TracedRequests:
    captured = []
    lock = threading.Lock()

    def read_mcp_request(self):
        request = super().read_mcp_request()
        if request:
            meta = request["params"]["_meta"]
            with self.lock:
                self.captured.append((request["id"], request["method"],
                                      self.headers.get("traceparent"), meta))
        return request


class TraceDocuments(TracedRequests, DocumentsHandler):
    pass


class TraceOperations(TracedRequests, EventOperations):
    pass


class Receiver(BaseHTTPRequestHandler):
    batches = []
    slow = False
    entered = threading.Event()

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/traces"
        assert self.headers["Content-Type"] == "application/json"
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.entered.set()
        if self.slow:
            time.sleep(1)
        else:
            self.batches.append(payload)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(b"{}")
        except (BrokenPipeError, ConnectionResetError):
            pass


def exchange(port, request, *, token=None, parent=None, raw=None):
    headers = {
        "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
        "MCP-Protocol-Version": VERSION, "Mcp-Method": request["method"],
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if parent:
        headers["traceparent"] = parent
        headers["tracestate"] = "private=" + FIXTURE_SECRET
        headers["baggage"] = "private=" + FIXTURE_SECRET
    if "name" in request["params"]:
        headers["Mcp-Name"] = request["params"]["name"]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    try:
        connection.request("POST", "/mcp", json.dumps(request) if raw is None else raw, headers)
        response = connection.getresponse()
        body = response.read()
        return response.status, response.getheader("traceparent"), body
    finally:
        connection.close()


def env_for(path, port):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("MCPGUARD_")}
    return {**clean, "MCPGUARD_TRACE_LOG": str(path), "MCPGUARD_OTLP_PORT": str(port)}


def read_lines(path):
    raw = path.read_text(encoding="utf-8")
    assert FIXTURE_SECRET not in raw
    return [json.loads(line) for line in raw.splitlines()]


def check_trace_graph(records, trace_id, parent, sent):
    trace = [record for record in records if record["trace_id"] == trace_id]
    gateway = next(item for item in trace if item["event"] == "mcp.gateway.receive")
    assert gateway["span_id"] == sent.split("-")[2]
    if parent:
        assert gateway["parent_span_id"] == parent
    spans = {item["span_id"]: item for item in trace}
    assert len(spans) == len(trace)
    for event in trace:
        if event is not gateway:
            assert event["parent_span_id"] == gateway["span_id"]
        assert event["duration_us"] >= 0
    return gateway, spans


def verify_primary(binary, temp, docs, ops, receiver):
    log = temp / "trace.jsonl"
    raw = temp / "stderr.log"
    fault = temp / "faults.json"
    fault.write_text(json.dumps({"rules": [{"id": "demo_trace_fault", "direction": "response",
        "requestId": "inject", "action": "http", "value": 503}]}), encoding="utf-8")
    config = Path(__file__).resolve().parents[2] / "configs/security.json"
    token = "local-" + FIXTURE_SECRET
    env = {**env_for(log, receiver), "MCPGUARD_SECURITY": "full",
           "MCPGUARD_POLICY": str(config), "MCPGUARD_BASELINES": str(temp / "pins.sqlite3"),
           "MCPGUARD_TOKEN": token, "MCPGUARD_FAULTS": "on", "MCPGUARD_FAULT_CONFIG": str(fault)}
    parent = "2222222222222222"
    caller = f"00-{SAMPLED}-{parent}-01"
    with raw.open("w+") as stderr, gateway_process(binary, docs, ops, env=env, stderr=stderr) as port:
        request = lookup("inject")
        request["params"]["_meta"].update({
            "traceparent": f"00-{UNSAMPLED}-{parent}-00",
            "tracestate": f"private={FIXTURE_SECRET}", "baggage": f"private={FIXTURE_SECRET}",
        })
        status, sent, body = exchange(port, request, token=token, parent=caller)
        assert status == 503 and json.loads(body)["id"] == "inject"
        assert sent.split("-")[1] == SAMPLED
        unsampled = lookup("metadata")
        unsampled["params"]["_meta"]["traceparent"] = f"01-{UNSAMPLED}-{parent}-00-future"
        status, sent_meta, body = exchange(port, unsampled, token=token)
        assert status == 200 and sent_meta.startswith(f"00-{UNSAMPLED}-") and sent_meta.endswith("-00")
        for invalid in (f"ff-{SAMPLED}-{parent}-01", f"00-{'0'*32}-{parent}-01",
                        f"00-A{SAMPLED[1:]}-{parent}-01", caller + "-extra", f"00-{SAMPLED}-{'0'*16}-01"):
            status, restarted, _ = exchange(port, unsampled, token=token, parent=invalid)
            assert status == 200 and restarted.split("-")[1] not in {SAMPLED, UNSAMPLED, "0" * 32}, (invalid, status, restarted)
        status, generated, wire = exchange(port, operation("fixture"), token=token)
        assert status == 200 and parse_events(wire)[-1]["result"]["structuredContent"] == {"total": 42}
        assert exchange(port, message("ping", 11))[0] == 401
        assert exchange(port, message("ping", 11), token=token, raw="{")[0] == 400
    assert "export_failures=0" in raw.read_text()
    rows = read_lines(log)
    report = summarize(iter(rows))
    assert report["observed_failure_amplification"] == 1.0, report
    gateway, spans = check_trace_graph(rows, SAMPLED, parent, sent)
    assert gateway["attributes"]["fault.injected"] is True and gateway["failed"]
    assert gateway["attributes"]["http.response.status_code"] == 503
    assert gateway["attributes"]["mcp.error.code"] == -32603
    assert gateway["attributes"]["mcp.first_byte_us"] <= gateway["duration_us"]
    assert gateway["attributes"]["http.response.body.size"] > 0
    assert any(r["attributes"].get("fault.rule_id") == "demo_trace_fault" and
               r["event"] == "mcp.fault.evaluate" for r in spans.values())
    assert any(r["attributes"].get("mcp.security.decision") == "ALLOW" for r in spans.values())
    assert any(r["attributes"].get("mcp.security.reason") == "invalid_token" for r in rows)
    assert any(r["attributes"].get("mcp.error.code") == -32700 for r in rows)
    check_trace_graph(rows, UNSAMPLED, parent, sent_meta)
    _, stream = check_trace_graph(rows, generated.split("-")[1], None, generated)
    assert any(x["event"] == "mcp.gateway.respond" for x in stream.values())
    outgoing = [(method, header, meta) for request_id, method, header, meta in TracedRequests.captured
                if request_id == "inject"]
    assert [method for method, _, _ in outgoing] == ["tools/list", "tools/call"]
    assert len({header for _, header, _ in outgoing}) == 2
    for method, header, meta in outgoing:
        assert header == meta["traceparent"] and "tracestate" not in meta and "baggage" not in meta
        assert header.split("-")[1] == SAMPLED
        span = spans[header.split("-")[2]]
        assert span["attributes"]["mcp.method"] == method
        assert span["attributes"]["mcp.upstream.name"] == "documents"
        assert span["attributes"]["http.response.status_code"] == 200
        assert span["attributes"]["mcp.first_byte_us"] > 0


def check_otlp():
    assert FIXTURE_SECRET not in json.dumps(Receiver.batches)
    exported = {}
    for batch in Receiver.batches:
        for resource in batch["resourceSpans"]:
            assert resource["resource"]["attributes"] == [
                {"key": "service.name", "value": {"stringValue": "mcpguard"}}
            ]
            for scope in resource["scopeSpans"]:
                assert scope["scope"]["name"] == "mcpguard.trace"
                for span in scope["spans"]:
                    assert re.fullmatch("[0-9a-f]{32}", span["traceId"])
                    assert re.fullmatch("[0-9a-f]{16}", span["spanId"])
                    assert type(span["kind"]) is int
                    assert int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
                    assert span["traceId"] != UNSAMPLED
                    exported[span["spanId"]] = span
    chain = [span for span in exported.values() if span["traceId"] == SAMPLED]
    assert {span["kind"] for span in chain} == {1, 2, 3}
    assert len(chain) >= 7


def unavailable(binary, temp, docs, receiver):
    Receiver.slow = True
    Receiver.entered.clear()
    log = temp / "overload.jsonl"
    stderr = temp / "overload.stderr"
    with stderr.open("w+") as output, gateway_process(binary, docs, env=env_for(log, receiver), stderr=output) as port:
        assert exchange(port, message("ping", 1))[0] == 200 and Receiver.entered.wait(2)
        with ThreadPoolExecutor(max_workers=12) as clients:
            statuses = list(clients.map(lambda i: exchange(port, message("ping", i))[0], range(200)))
        assert statuses == [200] * 200
        assert exchange(port, lookup("after-overload"))[0] == 200
    report = stderr.read_text()
    assert re.search(r"queue_dropped=[1-9][0-9]*", report), report
    assert re.search(r"export_failures=[1-9][0-9]*", report), report


@contextmanager
def collector_process(executable, temp):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    config = temp / "collector.yaml"
    config.write_text(f"""receivers:
  otlp:
    protocols:
      http:
        endpoint: 127.0.0.1:{port}
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
""", encoding="utf-8")
    logfile = temp / "collector.log"
    with logfile.open("w") as audit, subprocess.Popen([executable, "--config", config],
                                                      stdout=audit, stderr=subprocess.STDOUT) as process:
        try:
            ready_by = time.monotonic() + 25
            while time.monotonic() < ready_by:
                if process.poll() is not None:
                    raise RuntimeError(logfile.read_text())
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError(f"Collector did not bind loopback: {logfile.read_text()}")
            yield port
        finally:
            process.terminate()
            process.wait(timeout=8)


def run(binary, temp, collector):
    with documents_server(TraceDocuments) as docs, documents_server(TraceOperations) as ops:
        if collector:
            with collector_process(collector, temp) as port:
                verify_primary(binary, temp, docs, ops, port)
            log = (temp / "collector.log").read_text()
            assert SAMPLED in log and "demo_trace_fault" in log and "mcp.upstream.request" in log
        else:
            with documents_server(Receiver) as receiver:
                verify_primary(binary, temp, docs, ops, receiver)
                check_otlp()
                unavailable(binary, temp, docs, receiver)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--collector")
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True, exist_ok=False)
        run(args.binary, args.evidence_dir, args.collector)
    else:
        with tempfile.TemporaryDirectory() as path:
            run(args.binary, Path(path), args.collector)
