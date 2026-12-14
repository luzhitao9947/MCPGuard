"""Deterministic MCP client for the local exercise."""
import http.client
import json
import socket
from threading import Timer
import time

from servers.telemetry import span

VERSION = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"


def message(method, request_id, **params):
    params["_meta"] = {
        PREFIX + "protocolVersion": VERSION,
        PREFIX + "clientCapabilities": {},
        PREFIX + "clientInfo": {"name": "deterministic-agent", "version": "0.1.0"},
    }
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def exchange(port, request, changes=None, *, raw=None, verb="POST", path="/mcp", timeout=6, trace=None, deadline=None):
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": VERSION,
        "Mcp-Method": request["method"],
    }
    name = request["params"].get("name")
    if name:
        headers["Mcp-Name"] = name
    if trace:
        carrier = trace.carrier()
        headers["traceparent"] = carrier
        params = request["params"]
        request = {**request, "params": {**params, "_meta": {**params["_meta"], "traceparent": carrier}}}
    for key, value in (changes or {}).items():
        if value is None:
            headers.pop(key, None)
        else:
            headers[key] = value
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    timer = None
    try:
        if deadline is not None:
            connection.connect()
            transport = connection.sock
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("MCP deadline exceeded")

            def interrupt():
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = Timer(remaining, interrupt)
            timer.daemon = True
            timer.start()
        connection.request(verb, path, json.dumps(request) if raw is None else raw, headers)
        response = connection.getresponse()
        body = response.read()
        if response.getheader("Content-Type", "").startswith("application/json"):
            body = json.loads(body)
        return response.status, body
    finally:
        if timer:
            timer.cancel()
        connection.close()


def scenario(port, record=lambda *_: None):
    with span("mcp.agent.workflow") as workflow:
        catalog = None
        for index, method in enumerate(("server/discover", "tools/list", "tools/call"), start=1):
            if method == "tools/call":
                request = message(method, index, name=catalog, arguments={"query": "闸门"})
            else:
                request = message(method, index)
            with span("mcp.agent.step", workflow.carrier() if workflow else None,
                      **{"mcp.method": method, "workflow.step": index}) as step:
                with span("mcp.agent.client", step.carrier() if step else None,
                          **{"mcp.method": method}) as client:
                    status, response = exchange(port, request, trace=client)
                    if client:
                        client.attributes["http.response.status_code"] = status
                        client.failed = status != 200 or "error" in response
                if step:
                    step.failed = status != 200 or "error" in response
            record(request, status, response)
            if status != 200 or response.get("id") != index or "error" in response:
                raise RuntimeError(f"{method} failed: {(status, response)}")
            result = response["result"]
            if result["resultType"] != "complete":
                raise RuntimeError("Unexpected MCP result type")
            if method == "server/discover" and VERSION not in result["supportedVersions"]:
                raise RuntimeError("Protocol version not advertised")
            if method == "tools/list":
                catalog = result["tools"][0]["name"]
        return result["structuredContent"]
