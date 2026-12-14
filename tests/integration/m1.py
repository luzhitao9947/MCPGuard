import argparse
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agents.deterministic import PREFIX, VERSION, exchange, message, scenario
from servers.documents import DocumentsHandler


@contextmanager
def documents_server(handler=DocumentsHandler, *, backlog=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False)
    with server:
        if backlog is not None:
            server.request_queue_size = backlog
        server.server_bind()
        server.server_activate()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def gateway_process(binary, *upstreams, stderr=None, env=None, include_pid=False):
    if env is None:
        env = {key: value for key, value in os.environ.items() if not key.startswith("MCPGUARD_")}
    with subprocess.Popen([binary, "0", *map(str, upstreams)], stdout=subprocess.PIPE, stderr=stderr, text=True, env=env) as process:
        try:
            startup_timeout = float(os.environ.get("MCPGUARD_TEST_STARTUP_SECONDS", "5"))
            if not select.select([process.stdout], [], [], startup_timeout)[0]:
                raise RuntimeError("Gateway did not report its bound port")
            ready = re.fullmatch(r"MCPGuard listening on 127\.0\.0\.1:(\d+)\n", process.stdout.readline())
            if not ready:
                raise RuntimeError("Gateway failed to start")
            port = int(ready[1])
            yield (port, process.pid) if include_pid else port
        finally:
            process.terminate()
            try:
                code = process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                raise RuntimeError("Gateway did not exit on SIGTERM")
            if code != 0:
                raise RuntimeError(f"Gateway exited with code {code}")


def expect_error(port, request, expected_status, expected_code, **options):
    status, response = exchange(port, request, **options)
    assert (status, response["error"]["code"]) == (expected_status, expected_code), (status, response)
    return response


def verify(port):
    discover = message("server/discover", 1)
    status, result = exchange(port, message("tools/list", "catalog"))
    assert status == 200 and result["id"] == "catalog"
    assert result["result"]["ttlMs"] == 1000 and result["result"]["cacheScope"] == "private"
    assert result["result"]["tools"][0]["name"] == "documents__search"

    call = message("tools/call", 8, name="documents__search", arguments={"query": "季度"})
    status, response = exchange(port, call, {"Authorization": "Bearer local-test-only"})
    assert status == 200 and response["result"]["structuredContent"]["hits"][0]["id"] == "DOC-002"
    call["params"]["arguments"] = {"query": 4}
    response = expect_error(port, call, 400, -32602)
    assert response["id"] == 8 and response["error"]["message"] == "Expected a document query"
    expect_error(port, call, 400, -32020, changes={"Mcp-Name": "search"})
    expect_error(port, call, 400, -32020, changes={"Mcp-Name": None})
    expect_error(port, discover, 400, -32020, changes={"Mcp-Method": "tools/list"})
    expect_error(port, discover, 400, -32020, changes={"MCP-Protocol-Version": None})
    expect_error(port, discover, 400, -32020, changes={"MCP-Protocol-Version": "2025-11-25"})

    unknown = message("tools/list", "version")
    unknown["params"]["_meta"][PREFIX + "protocolVersion"] = "2025-11-25"
    version_error = expect_error(port, unknown, 400, -32022,
                                 changes={"MCP-Protocol-Version": "2025-11-25"})
    assert version_error["error"]["data"] == {"requested": "2025-11-25", "supported": [VERSION]}
    expect_error(port, message("no/such/method", 5), 404, -32601)
    expect_error(port, discover, 400, -32700, raw=b'{"broken":')
    expect_error(port, discover, 400, -32600, raw=b"[]")
    expect_error(port, discover, 400, -32600, raw=json.dumps({**discover, "id": None}))
    expect_error(port, discover, 400, -32602, raw=json.dumps({**discover, "params": {}}))
    expect_error(port, message("tools/list", 7, cursor="unrecognized"), 400, -32602)
    expect_error(port, message("tools/call", 7, name="unregistered__search"), 400, -32602)
    notification = message("notifications/initialized", 1)
    notification.pop("id")
    assert exchange(port, discover, raw=json.dumps(notification)) == (400, b"")
    for options, expected in (
        ({"verb": "GET"}, 405),
        ({"verb": "DELETE"}, 405),
        ({"path": "/other"}, 404),
        ({"changes": {"Origin": "http://example.invalid"}}, 403),
        ({"changes": {"Content-Type": "text/plain"}}, 415),
        ({"changes": {"Accept": "application/json"}}, 406),
        ({"raw": b"x" * 65537}, 413),
    ):
        assert exchange(port, discover, **options)[0] == expected
    assert exchange(port, message("ping", "healthy"))[1]["id"] == "healthy"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("gateway")
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    with documents_server() as upstream, gateway_process(args.gateway, upstream) as port:
        if args.demo:
            def show(request, status, payload):
                print(json.dumps({"request": request, "http_status": status, "response": payload},
                                 ensure_ascii=False, indent=2))
            result = scenario(port, show)
        else:
            result = scenario(port)
            verify(port)
        assert result["hits"] == [{"id": "DOC-001", "title": "闸门巡检记录"}]
    if not args.demo:
        with gateway_process(args.gateway, upstream) as port:
            error = expect_error(port, message("tools/list", 1), 502, -32603)
            assert error["error"]["message"] == "Invalid or unavailable upstream"
            assert exchange(port, message("server/discover", 2))[0] == 200


if __name__ == "__main__":
    main()
