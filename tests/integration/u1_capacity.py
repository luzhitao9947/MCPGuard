"""Exercise admission and response classification over real loopback sockets."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time

from m1 import documents_server, gateway_process
from m2 import StreamFixture, parse_events, stream_connection
from m4 import env_for
from servers.operations import OperationsHandler
from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler


class HeldDocuments(DocumentsHandler):
    entered = threading.Condition()
    release = threading.Event()
    count = 0
    arrivals = []

    def do_POST(self):
        rpc = self.read_mcp_request()
        if not rpc:
            return
        with self.entered:
            self.arrivals.append(rpc["id"])
        query = rpc["params"].get("arguments", {}).get("query")
        if query and query.startswith("hold"):
            with self.entered:
                HeldDocuments.count += 1
                self.entered.notify_all()
            self.release.wait(3)
        if query == "upstream_busy":
            self.reply(rpc["id"], error={"code": -32603, "message": "Fixture busy"}, status=503)
        else:
            try:
                self.reply(rpc["id"], result={"content": [], "structuredContent": {"hits": []}})
            except (BrokenPipeError, ConnectionResetError):
                pass


def exchange(port, rpc=None, *, path="/mcp", verb="POST"):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Connection": "close"}
    if rpc:
        headers["Mcp-Method"] = rpc["method"]
        name = rpc["params"].get("name")
        if name:
            headers["Mcp-Name"] = name
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(verb, path, json.dumps(rpc).encode() if rpc else None, headers)
        reply = conn.getresponse()
        return reply.status, reply.getheader("Mcpguard-Reason"), reply.read()
    finally:
        conn.close()


def lookup(port, identity, query="normal"):
    return exchange(port, message("tools/call", identity, name="documents__search", arguments={"query": query}))


def metrics(port):
    status, _, body = exchange(port, path="/metrics", verb="GET")
    assert status == 200, status
    return {line.rsplit(" ", 1)[0]: int(line.rsplit(" ", 1)[1])
            for line in body.decode().splitlines() if line and not line.startswith("#")}


def reason_count(report, reason):
    return report[f'mcpguard_response_reason_total{{reason="{reason}"}}']


def saturation(port, instrumented):
    HeldDocuments.count = 0
    HeldDocuments.release.clear()
    with ThreadPoolExecutor(32) as pool:
        jobs = [pool.submit(lookup, port, f"hold-{i}", "hold") for i in range(32)]
        try:
            with HeldDocuments.entered:
                assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == 32, timeout=1.6)
            if instrumented:
                assert metrics(port)["mcpguard_proxy_active_requests"] == 32
            status, reason, body = lookup(port, "overflow")
            assert status == 503 and json.loads(body)["error"]["message"] == "Gateway busy"
            assert reason == ("gateway_global_limit" if instrumented else None)
        finally:
            HeldDocuments.release.set()
        assert all(job.result()[0] == 200 for job in jobs)


def run(binary, baseline):
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldDocuments, backlog=128) as docs:
        config = Path(temp) / "faults.json"
        config.write_text(json.dumps({"rules": [
            {"id": "test_503", "action": "http", "value": 503,
             "direction": "response", "requestId": "fault-busy"}
        ]}), encoding="utf-8")
        env = {**env_for(config), "MCPGUARD_METRICS": "on"}
        with gateway_process(binary, docs, env=env) as port:
            saturation(port, not baseline)
            assert lookup(port, "remote-busy", "upstream_busy")[:2] == (
                503, None if baseline else "upstream_http_503")
            assert lookup(port, "fault-busy")[:2] == (503, None if baseline else "fault_injected_503")
            if not baseline:
                report = metrics(port)
                assert report["mcpguard_proxy_offered_total"] == 35
                assert report["mcpguard_proxy_admitted_total"] == 34
                assert report["mcpguard_proxy_active_peak"] == 32
                for reason in ("gateway_global_limit", "upstream_http_503", "fault_injected_503"):
                    assert reason_count(report, reason) == 1, report
    print("32 active requests; global admission, genuine upstream 503 and injected 503 observed")


def wait_metrics(port, key, wanted):
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        if metrics(port)[key] == wanted:
            return
        time.sleep(0.006)
    raise AssertionError((key, wanted, metrics(port)))


def hold(pool, port, identity):
    HeldDocuments.release.clear()
    HeldDocuments.count = 0
    HeldDocuments.arrivals.clear()
    job = pool.submit(lookup, port, identity, "hold")
    with HeldDocuments.entered:
        assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == 1, timeout=1)
    return job


def waiting_socket(port, identity):
    rpc = message("tools/call", identity, name="documents__search", arguments={"query": "normal"})
    payload = json.dumps(rpc).encode()
    header = (f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(payload)}\r\n"
              f"Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n"
              f"MCP-Protocol-Version: {VERSION}\r\nMcp-Method: tools/call\r\n"
              "Mcp-Name: documents__search\r\nConnection: close\r\n\r\n")
    client = socket.create_connection(("127.0.0.1", port), timeout=3)
    client.sendall(header.encode() + payload)
    return client


def governance(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldDocuments, backlog=128) as docs, \
            documents_server(OperationsHandler) as ops:
        env = {**env_for(Path(temp) / "unused", "off"), "MCPGUARD_METRICS": "on"}
        queued_env = {**env, "MCPGUARD_MAX_ACTIVE": "1", "MCPGUARD_MAX_QUEUE": "2",
                      "MCPGUARD_QUEUE_MS": "1000"}
        with gateway_process(binary, docs, ops, env=queued_env) as port, ThreadPoolExecutor(4) as pool:
            active = hold(pool, port, "blocking")
            waiter = pool.submit(lookup, port, "wait-1")
            wait_metrics(port, "mcpguard_proxy_queued_requests", 1)
            client = waiting_socket(port, "abandoned")
            try:
                wait_metrics(port, "mcpguard_proxy_queued_requests", 2)
                assert lookup(port, "queue-full")[:2] == (503, "gateway_queue_full")
            finally:
                client.close()
            wait_metrics(port, "mcpguard_proxy_queue_cancelled_total", 1)
            later = pool.submit(lookup, port, "wait-2")
            wait_metrics(port, "mcpguard_proxy_queued_requests", 2)
            HeldDocuments.release.set()
            assert active.result()[0] == waiter.result()[0] == later.result()[0] == 200
            assert HeldDocuments.arrivals == ["blocking", "wait-1", "wait-2"]
            wait_metrics(port, "mcpguard_proxy_active_requests", 0)
            report = metrics(port)
            assert report["mcpguard_proxy_queue_wait_us_total"] > 0
            assert report["mcpguard_proxy_queued_peak"] == 2
            assert report["mcpguard_app_buffer_peak_bytes"] > 0
            assert report["mcpguard_upstream_requests_peak"] == 1

        with gateway_process(binary, docs, env={**queued_env, "MCPGUARD_QUEUE_MS": "80"}) as port, \
                ThreadPoolExecutor(2) as pool:
            active = hold(pool, port, "hold-for-queue-timeout")
            try:
                assert lookup(port, "wait-too-long")[:2] == (503, "gateway_queue_timeout")
                assert reason_count(metrics(port), "gateway_queue_timeout") == 1
            finally:
                HeldDocuments.release.set()
            assert active.result()[0] == 200

        with gateway_process(binary, docs, env={**env, "MCPGUARD_DEADLINE_MS": "200"}) as port, \
                ThreadPoolExecutor(1) as pool:
            active = hold(pool, port, "over-deadline")
            try:
                assert active.result()[:2] == (504, "gateway_request_deadline")
                assert metrics(port)["mcpguard_upstream_requests"] == 0
            finally:
                HeldDocuments.release.set()

        isolated = {**env, "MCPGUARD_MAX_ACTIVE": "4", "MCPGUARD_DOCUMENTS_ACTIVE": "1"}
        with gateway_process(binary, docs, ops, env=isolated) as port, ThreadPoolExecutor(2) as pool:
            active = hold(pool, port, "hold-documents")
            try:
                assert lookup(port, "another-document")[:2] == (503, "gateway_upstream_limit")
                rpc = message("tools/call", "independent", name="operations__add", arguments={"left": 2, "right": 3})
                status, _, body = exchange(port, rpc)
                assert status == 200 and json.loads(body)["result"]["structuredContent"]["total"] == 5
            finally:
                HeldDocuments.release.set()
            assert active.result()[0] == 200
    print("FIFO, queue full, disconnect, queue timeout, request deadline and upstream isolation passed")


def queue_lifecycle(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldDocuments, backlog=128) as docs:
        env = {**env_for(Path(temp) / "unused", "off"), "MCPGUARD_METRICS": "on",
               "MCPGUARD_MAX_ACTIVE": "1", "MCPGUARD_MAX_QUEUE": "3", "MCPGUARD_QUEUE_MS": "1200"}
        client = None
        try:
            with ThreadPoolExecutor(3) as pool:
                with gateway_process(binary, docs, env=env) as port:
                    first = hold(pool, port, "shutdown-active")
                    with waiting_socket(port, "rst") as rst:
                        wait_metrics(port, "mcpguard_proxy_queued_requests", 1)
                        rst.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    wait_metrics(port, "mcpguard_proxy_queue_cancelled_total", 1)
                    with waiting_socket(port, "write-half-close") as half:
                        wait_metrics(port, "mcpguard_proxy_queued_requests", 1)
                        half.shutdown(socket.SHUT_WR)
                        wait_metrics(port, "mcpguard_proxy_queue_cancelled_total", 2)
                    client = waiting_socket(port, "shutdown-queued")
                    wait_metrics(port, "mcpguard_proxy_queued_requests", 1)
                assert client.recv(1) == b"", "Queued connection remained open after shutdown"
                try:
                    first.result()
                except (ConnectionError, http.client.HTTPException):
                    pass
        finally:
            if client:
                client.close()
            HeldDocuments.release.set()
    print("raw RST, recorded HTTP half-close boundary and shutdown with queued work verified")


def streaming(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldDocuments) as docs, \
            documents_server(StreamFixture) as ops:
        env = {**env_for(Path(temp) / "unused", "off"), "MCPGUARD_METRICS": "on"}
        with gateway_process(binary, docs, ops, env=env) as port, ThreadPoolExecutor(2) as pool:
            def read_stream():
                with stream_connection(port, "large", receive_buffer=65536) as conn:
                    response = conn.getresponse()
                    assert response.status == 200
                    time.sleep(0.28)
                    return parse_events(response.read())

            results = list(pool.map(lambda _: read_stream(), range(2)))
            assert all(len(events) == 186 and events[-1]["id"] == "calculation" for events in results)
            report = metrics(port)
            assert report["mcpguard_upstream_requests_peak"] >= 2, report
            assert report["mcpguard_backpressure_total"] > 0 and report["mcpguard_backpressure_us_total"] > 0
            assert report['mcpguard_buffer_peak_bytes{kind="sse"}'] > 19000
            assert report['mcpguard_buffer_peak_bytes{kind="downstream"}'] >= 65536
            assert all(report[f'mcpguard_buffer_bytes{{kind="{kind}"}}'] == 0
                       for kind in ("request", "upstream_body", "sse", "downstream"))
    print("two slow SSE clients received all events; buffer and backpressure counters verified")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--diagnose-only", action="store_true")
    args = parser.parse_args()
    run(args.binary, args.baseline)
    if not args.baseline and not args.diagnose_only:
        governance(args.binary)
        queue_lifecycle(args.binary)
        streaming(args.binary)
