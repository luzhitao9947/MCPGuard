"""Loopback-only M4 fault cases. Faults run in the C gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import tempfile
import time

from m1 import documents_server, gateway_process
from m2 import operation, parse_events, stream_connection
from agents.deterministic import VERSION, exchange, message
from servers.operations import OperationsHandler


class EventOperations(OperationsHandler):
    def fixture_reply(self, request_id, method, params):
        if method != "tools/call" or not params["_meta"].get("example.test/mode"):
            super().fixture_reply(request_id, method, params)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for progress in (1, 2):
            notification = {"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": "calc", "progress": progress}}
            self.wfile.write(b"data: " + json.dumps(notification).encode() + b"\n\n")
        final = {"jsonrpc": "2.0", "id": request_id, "result": {
            "resultType": "complete", "content": [], "structuredContent": {"total": 42}
        }}
        self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")


def lookup(request_id, query="闸门"):
    return message("tools/call", request_id, name="documents__search", arguments={"query": query})


def env_for(path, mode="on"):
    clean = {key: value for key, value in os.environ.items() if not key.startswith("MCPGUARD_")}
    return {**clean, "MCPGUARD_SECURITY": "off", "MCPGUARD_FAULTS": mode,
            "MCPGUARD_FAULT_CONFIG": str(path)}


def rule(name, action, direction="response", **kwargs):
    return {"id": name, "requestId": name, "direction": direction, "action": action, **kwargs}


def check_error(port, request_id, status, query="闸门"):
    code, body = exchange(port, lookup(request_id, query))
    assert code == status and body["id"] == request_id and body["error"]["code"] == -32603, (code, body)


def timeout_call(port):
    request = lookup("timeout")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.15)
    try:
        connection.request("POST", "/mcp", json.dumps(request), {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "documents__search"
        })
        try:
            connection.getresponse()
        except TimeoutError:
            return
        raise AssertionError("Expected a client-side timeout")
    finally:
        connection.close()


def main_suite(binary, path, docs, ops):
    cases = [
        rule("slow", "delay", value=430, upstream="documents"),
        rule("short-delay", "delay", "request", value=70),
        rule("timeout", "timeout", value=450),
        rule("status500", "http", value=500),
        rule("status502", "http", "request", value=502),
        rule("status503", "http", value=503),
        rule("rpc", "rpc"),
        rule("invalid", "bad_json"),
        rule("mutate", "mutate"),
        rule("tool-error", "tool_error"),
        rule("drop-once", "drop", limit=1),
        rule("contains", "rpc", "request", contains="fixture-match"),
        rule("miss", "http", value=503, contains="fixture-match"),
        rule("wrong-source", "http", value=503, upstream="operations"),
        rule("not-started", "http", value=503, startMs=600000),
        rule("active-window", "rpc", endMs=600000),
        rule("never", "http", value=500, probabilityBps=0),
        rule("always", "rpc", probabilityBps=10000),
        rule("response-contains", "http", value=500, contains="DOC-001"),
        rule("arithmetic-fail", "http", "request", value=503, tool="operations__add"),
        rule("medium-delay", "delay", value=120, tool="documents__search"),
        rule("cut", "sse_cut", "event", requestId="calculation"),
        rule("broken-sse", "bad_json", requestId="calculation", contains='"total":42'),
        rule("duplicate", "sse_duplicate", "event", requestId="calculation"),
        rule("reorder", "sse_reorder", "event", requestId="calculation"),
    ]
    # Install one event rule at a time below so identical stream request IDs remain intentional.
    path.write_text(json.dumps({"seed": 9284, "rules": cases[:21]}), encoding="utf-8")
    with tempfile.TemporaryFile(mode="w+") as audit:
        with gateway_process(binary, docs, ops, env=env_for(path), stderr=audit) as port:
            with ThreadPoolExecutor(1) as worker:
                start = time.monotonic()
                slow = worker.submit(exchange, port, lookup("slow"))
                assert exchange(port, operation())[0] == 200 and not slow.done()
                assert slow.result()[0] == 200 and time.monotonic() - start >= 0.40
            start = time.monotonic()
            assert exchange(port, lookup("short-delay"))[0] == 200 and time.monotonic() - start >= 0.06
            timeout_call(port)
            for status in (500, 502, 503):
                check_error(port, f"status{status}", status)
            check_error(port, "rpc", 200)
            try:
                exchange(port, lookup("invalid"))
                raise AssertionError("Expected invalid JSON bytes")
            except json.JSONDecodeError:
                pass
            code, body = exchange(port, lookup("mutate"))
            assert code == 200 and body["result"]["content"][0]["text"] == "Synthetic response mutation"
            assert body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
            code, body = exchange(port, lookup("tool-error"))
            assert code == 200 and body["result"]["isError"] and body["id"] == "tool-error"
            try:
                exchange(port, lookup("drop-once"))
                raise AssertionError("Expected the connection to close before response")
            except http.client.RemoteDisconnected:
                pass
            assert exchange(port, lookup("drop-once"))[0] == 200
            check_error(port, "contains", 200, "fixture-match")
            for request_id in ("miss", "wrong-source", "not-started", "never"):
                assert exchange(port, lookup(request_id))[0] == 200
            for request_id in ("always", "active-window"):
                check_error(port, request_id, 200)
            check_error(port, "response-contains", 500)
            arithmetic = {**operation(), "id": "arithmetic-fail"}
            code, result = exchange(port, arithmetic)
            assert code == 503 and result["id"] == "arithmetic-fail"
            start = time.monotonic()
            assert exchange(port, lookup("medium-delay"))[0] == 200 and time.monotonic() - start >= 0.10
            assert exchange(port, message("ping", 9))[0] == 200
        audit.seek(0)
        log = audit.read()
        assert "fault=enabled seed=9284 rules=21" in log and log.count("rule=drop-once ") == 1
        assert "rule=slow " in log and "fixture-match" not in log

    with gateway_process(binary, docs, ops, env=env_for(path, "off")) as port:
        for request_id in ("status500", "mutate", "drop-once"):
            status, body = exchange(port, lookup(request_id))
            assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"

    for case in cases[21:]:
        path.write_text(json.dumps({"rules": [case]}), encoding="utf-8")
        with gateway_process(binary, docs, ops, env=env_for(path)) as port:
            with stream_connection(port, "fixed-fixture") as connection:
                response = connection.getresponse()
                assert response.status == 200
                if case["id"] == "cut":
                    try:
                        response.read()
                        raise AssertionError("Expected interrupted SSE stream")
                    except http.client.IncompleteRead as error:
                        assert len(parse_events(error.partial)) == 1
                elif case["id"] == "broken-sse":
                    wire = response.read()
                    assert wire.endswith(b"data: {\n\n")
                    assert len(parse_events(wire[:-9])) == 2
                else:
                    events = parse_events(response.read())
                    progress = [event["params"]["progress"] for event in events[:-1]]
                    assert progress == ([1, 1, 2] if case["id"] == "duplicate" else [2, 1])
                    assert events[-1]["result"]["structuredContent"] == {"total": 42}


def reproducibility(binary, path, docs):
    def replay(seed):
        path.write_text(json.dumps({"seed": seed, "rules": [
            {"id": "ordinal", "direction": "request", "action": "http", "sequence": 2, "value": 502},
            {"id": "random", "direction": "request", "action": "http", "probabilityBps": 5000, "value": 503}
        ]}), encoding="utf-8")
        with gateway_process(binary, docs, env=env_for(path)) as port:
            return [exchange(port, lookup(index))[0] for index in range(32)]
    first = replay(20)
    assert first[1] == 502 and first.count(502) == 1
    assert 200 in first and 503 in first
    assert replay(20) == first and replay(21) != first


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("gateway")
    binary = parser.parse_args().gateway
    with tempfile.TemporaryDirectory() as temp, documents_server() as docs, \
            documents_server(EventOperations) as ops:
        path = Path(temp) / "faults.json"
        main_suite(binary, path, docs, ops)
        reproducibility(binary, path, docs)
