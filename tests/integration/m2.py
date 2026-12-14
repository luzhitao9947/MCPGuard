"""Local multi-upstream and streaming acceptance checks."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import select
import socket
import tempfile
import threading
import time

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from servers.operations import OperationsHandler

started = threading.Event()
cancelled = threading.Event()


class StreamFixture(OperationsHandler):
    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is None:
            return
        kind = request["params"]["_meta"].get("example.test/mode") if request["method"] == "tools/call" else None
        if not kind:
            self.fixture_reply(request["id"], request["method"], request["params"])
            return
        if kind == "oversize-json":
            payload = b" " * (256 * 1024 + 1)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if kind == "stall":
            started.set()
            self.connection.settimeout(3)
            self.rfile.read(1)
            return

        chunked = kind == "fragmented"
        if chunked:
            self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def write(data):
            if chunked:
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            else:
                self.wfile.write(data)
        notice = {"jsonrpc": "2.0", "method": "notifications/progress",
                  "params": {"progressToken": "calc", "progress": 1, "message": "计算"}}
        final = {"jsonrpc": "2.0", "id": request["id"],
                 "result": {"resultType": "complete", "content": [],
                            "structuredContent": {"total": 42}}}
        try:
            if kind == "large":
                for index in range(185):
                    notice["params"]["progress"] = index + 1
                    notice["params"]["message"] = "x" * 19000
                    self.wfile.write(b"data: " + json.dumps(notice).encode() + b"\n\n")
            elif kind != "final":
                wire = json.dumps(notice, ensure_ascii=False, indent=1).encode().splitlines()
                encoded = b": fixture comment\r\n" + b"\r\n".join(b"data: " + line for line in wire) + b"\r\n\r\n"
                for byte in encoded:
                    write(bytes((byte,)))
                    if byte == 0xe8:
                        time.sleep(0.01)
            if kind == "cancel":
                readable, _, _ = select.select([self.connection], [], [], 1.5)
                if readable and self.connection.recv(1) == b"":
                    cancelled.set()
                return
            if kind == "truncated":
                self.wfile.write(b'data: {"jsonrpc": "2.0",')
                return
            if kind == "wrong-id":
                final["id"] = "other"
            if kind == "oversize":
                self.wfile.write(b"data: " + b"x" * 33000 + b"\n\n")
                return
            write(b"data: " + json.dumps(final).encode() + b"\n\n")
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            return


def operation(kind=None):
    call = message("tools/call", "calculation", name="operations__add", arguments={"left": 13, "right": 29})
    if kind:
        call["params"]["_meta"].update({"example.test/mode": kind, "progressToken": "calc"})
    return call


def stream_connection(port, kind, receive_buffer=None):
    request = operation(kind)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.connect()
    if receive_buffer:
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
    conn.request("POST", "/mcp", json.dumps(request), {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": VERSION,
        "Mcp-Method": request["method"],
        "Mcp-Name": request["params"]["name"],
        "Connection": "close",
    })
    return closing(conn)


def parse_events(response_bytes):
    return [json.loads(line[6:]) for line in response_bytes.splitlines() if line.startswith(b"data: ")]


def m2_test(binary):
    with tempfile.TemporaryFile(mode="w+") as audit:
        with documents_server() as docs, documents_server(StreamFixture) as ops:
            with gateway_process(binary, docs, ops, stderr=audit) as port:
                status, body = exchange(port, message("tools/list", 1))
                assert status == 200
                assert [tool["name"] for tool in body["result"]["tools"]] == ["documents__search", "operations__add"]
                assert body["result"]["ttlMs"] == 500 and body["result"]["cacheScope"] == "private"
                status, body = exchange(port, operation())
                assert status == 200 and body["result"]["structuredContent"]["total"] == 42
                status, _ = exchange(port, operation(), {"Mcp-Name": "documents__search"})
                assert status == 400

                with ThreadPoolExecutor(max_workers=2) as workers:
                    stalled = workers.submit(exchange, port, operation("stall"))
                    assert started.wait(1)
                    status, body = exchange(port, message("tools/call", 17, name="documents__search",
                                                         arguments={"query": "季度"}))
                    assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-002"
                    assert not stalled.done(), "independent document request was blocked by stalled upstream"
                    assert stalled.result()[0] == 504

                status, error = exchange(port, operation("oversize-json"))
                assert status == 502 and error["error"]["code"] == -32603

                for kind, count in (("fragmented", 2), ("final", 1)):
                    with stream_connection(port, kind) as connection:
                        response = connection.getresponse()
                        assert response.status == 200
                        assert response.getheader("Content-Type") == "text/event-stream"
                        events = parse_events(response.read())
                        assert len(events) == count and events[-1]["result"]["structuredContent"]["total"] == 42
                        if count == 2:
                            assert events[0]["params"]["message"] == "计算"

                for kind in ("truncated", "wrong-id", "oversize"):
                    with stream_connection(port, kind) as connection:
                        response = connection.getresponse()
                        assert response.status == 200
                        try:
                            response.read()
                            raise AssertionError("truncated SSE stream terminated cleanly")
                        except http.client.IncompleteRead as error:
                            events = parse_events(error.partial)
                            assert len(events) == 1 and events[0]["method"] == "notifications/progress"

                with stream_connection(port, "cancel") as connection:
                    response = connection.getresponse()
                    assert response.readline().startswith(b"data: ")
                    response.close()
                assert cancelled.wait(1.6), "downstream cancellation did not close upstream promptly"

                with stream_connection(port, "large", receive_buffer=65536) as connection:
                    response = connection.getresponse()
                    time.sleep(0.25)
                    assert exchange(port, message("ping", 18))[0] == 200
                    try:
                        events = parse_events(response.read())
                    except http.client.IncompleteRead as error:
                        audit.seek(0)
                        raise AssertionError(audit.read()) from error
                    assert len(events) == 186 and events[-1]["result"]["structuredContent"]["total"] == 42
        audit.seek(0)
        records = audit.read()
        assert "request=cancelled" in records, records
        assert "sse_backpressure=applied" in records, records

    with documents_server() as docs, gateway_process(binary, docs, ops) as port:
        status, body = exchange(port, message("tools/list", 3))
        assert status == 200 and body["result"]["ttlMs"] == 0
        assert [tool["name"] for tool in body["result"]["tools"]] == ["documents__search"]
        assert exchange(port, operation())[0] == 502


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("gateway")
    m2_test(parser.parse_args().gateway)

