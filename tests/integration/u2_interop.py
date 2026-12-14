"""Wire-level interoperability tests for the two pinned MCP revisions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
import time

from m1 import documents_server, gateway_process
from m2 import StreamFixture
from m3 import MutableDocuments, state
from m4 import EventOperations, env_for
from u1_capacity import HeldDocuments, wait_metrics
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler

VERSION = "2025-11-25"
PATH = "/mcp/legacy"
TOKEN = "local-fixture-token-for-interop-2025-11"
ROOT = Path(__file__).resolve().parents[2]


def rpc(method, request_id=None, **params):
    body = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params:
        body["params"] = params
    return body


def call(port, body=None, *, session=None, token=None, verb="POST", changes=None):
    headers = {"Content-Type": "application/json", "Connection": "close",
               "Accept": "text/event-stream" if verb == "GET" else "application/json, text/event-stream"}
    if session:
        headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": VERSION})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for key, value in (changes or {}).items():
        if value is None:
            headers.pop(key, None)
        else:
            headers[key] = value
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(verb, PATH, json.dumps(body).encode() if body is not None else None, headers)
        response = conn.getresponse()
        raw = response.read()
        media = response.getheader("Content-Type", "")
        return response.status, {k.lower(): v for k, v in response.getheaders()}, (
            json.loads(raw) if raw and media.startswith("application/json") else raw)
    finally:
        conn.close()


def opening(version=VERSION):
    return rpc("initialize", 1, protocolVersion=version, capabilities={},
               clientInfo={"name": "interop fixture", "version": "1"})


def initialize(port, *, version=VERSION, token=None, ready=True):
    status, headers, answer = call(port, opening(version), token=token)
    assert status == 200 and answer["id"] == 1, (status, answer)
    result = answer["result"]
    assert result["protocolVersion"] == VERSION and result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] and "resultType" not in result and "supportedVersions" not in result
    session = headers["mcp-session-id"]
    assert len(session) == 32 and all(c in "0123456789abcdef" for c in session)
    if ready:
        notify(port, session, token)
    return session


def notify(port, session, token=None):
    status, _, body = call(port, rpc("notifications/initialized"), session=session, token=token)
    assert status == 202 and body == b""


def run_tool(request_id, name="documents__search", **args):
    return rpc("tools/call", request_id, name=name, arguments=args)


def sse_events(raw):
    events = []
    for event in raw.split(b"\n\n"):
        if not event:
            continue
        lines = event.splitlines()
        assert len(lines) == 2 and lines[0].startswith(b"id: ") and lines[1].startswith(b"data: "), lines
        events.append((lines[0][4:].decode(), json.loads(lines[1][6:])))
    return events


def streaming_rpc(i):
    body = run_tool(i, "operations__add", left=13, right=29)
    body["params"]["_meta"] = {"example.test/mode": "fixture", "progressToken": "calc"}
    return body


def protocol_cases(binary, env, docs, ops):
    with gateway_process(binary, docs, ops) as port:
        assert call(port, opening())[0] == 404
    with gateway_process(binary, docs, ops, env=env) as port:
        session = initialize(port, version="2024-11-05", ready=False)
        assert call(port, rpc("tools/list", 2), session=session)[0] == 400
        notify(port, session)
        status, _, catalog = call(port, rpc("tools/list", 2), session=session,
                                  changes={"MCP-Protocol-Version": None})
        assert status == 200 and [t["name"] for t in catalog["result"]["tools"]] == [
            "documents__search", "operations__add"]
        assert not {"resultType", "cacheScope", "ttlMs"} & catalog["result"].keys()
        assert call(port, rpc("tools/list", 3), session=session,
                    changes={"MCP-Protocol-Version": "invalid"})[0] == 400
        assert call(port, rpc("tools/list", 3))[0] == 400
        assert call(port, rpc("tools/list", 3), session="f" * 32)[0] == 404
        assert call(port, rpc("tools/list", 3), session=session, changes={"Origin": "https://example.invalid"})[0] == 403
        assert call(port, rpc("resources/list", 4), session=session)[2]["error"]["code"] == -32601
        body = run_tool(5, query="闸门")
        body["params"]["task"] = {}
        assert call(port, body, session=session)[2]["error"]["code"] == -32602

        status, _, result = call(port, run_tool(6, query="闸门"), session=session)
        assert status == 200 and result["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
        assert "resultType" not in result["result"]
        modern_code, modern = exchange(port, message("tools/list", 100))
        assert modern_code == 200 and modern["result"]["resultType"] == "complete"
        assert "ttlMs" in modern["result"]
        assert call(port, session=session, verb="GET")[0] == 405
        assert call(port, session=session, verb="GET", changes={"Accept": "text/plain"})[0] == 406

        status, headers, raw = call(port, streaming_rpc(7), session=session)
        assert status == 200 and headers["content-type"] == "text/event-stream"
        events = sse_events(raw)
        assert len(events) == 3
        assert events[-1][1]["id"] == 7 and events[-1][1]["result"]["structuredContent"]["total"] == 42
        assert "resultType" not in events[-1][1]["result"]
        cursor = events[0][0]
        replay = call(port, session=session, verb="GET", changes={"Last-Event-ID": cursor})
        assert replay[0] == 200 and sse_events(replay[2]) == events[1:]
        assert call(port, session=session, verb="GET", changes={"Last-Event-ID": events[-1][0]})[2] == b""

        other = initialize(port)
        assert call(port, session=other, verb="GET", changes={"Last-Event-ID": cursor})[0] == 410
        assert len(sse_events(call(port, streaming_rpc(8), session=session)[2])) == 3
        assert call(port, session=session, verb="GET", changes={"Last-Event-ID": cursor})[0] == 410
        assert call(port, session=session, verb="DELETE")[0] == 204
        assert call(port, rpc("ping", 9), session=session)[0] == 404
        assert call(port, rpc("ping", 9), session=other)[0] == 200
        for _ in range(31):
            initialize(port, ready=False)
        assert call(port, opening())[0] == 503
        assert call(port, session=other, verb="DELETE")[0] == 204
        initialize(port, ready=False)


def safety_cases(binary, env, temp):
    # The legacy path uses the same security engine and persistent fingerprint baseline.
    state()
    protected = {**env, "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
                 "MCPGUARD_POLICY": str(ROOT / "configs/security.json"),
                 "MCPGUARD_BASELINES": str(temp / "interop.db")}
    with documents_server(MutableDocuments) as docs, gateway_process(binary, docs, env=protected) as port:
        assert call(port, opening())[0] == 401
        session = initialize(port, token=TOKEN)
        answer = call(port, run_tool(1, query="fixture"), session=session, token=TOKEN)
        assert answer[0] == 200 and answer[2]["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
        rejected = call(port, run_tool(2, query="mcpguard-block"), session=session, token=TOKEN)
        assert rejected[0] == 403 and rejected[2]["error"]["data"]["reason"] == "argument_marker"
        assert call(port, session=session, verb="DELETE")[0] == 401
        assert call(port, rpc("ping", 3), session=session, token=TOKEN)[0] == 200


def cancellation(binary, env):
    with documents_server(HeldDocuments) as docs, gateway_process(
            binary, docs, env={**env, "MCPGUARD_METRICS": "on"}) as port, ThreadPoolExecutor(1) as pool:
        one, two = initialize(port), initialize(port)
        for cancel_with_delete in (False, True):
            HeldDocuments.count = 0
            HeldDocuments.release.clear()
            active = pool.submit(call, port, run_tool(29, query="hold"), session=one)
            try:
                with HeldDocuments.entered:
                    assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == 1, timeout=1.2)
                assert call(port, run_tool(29, query="hold"), session=one)[0] == 400
                notification = rpc("notifications/cancelled", requestId=29)
                assert call(port, notification, session=two)[0] == 202
                assert not active.done()
                if cancel_with_delete:
                    assert call(port, session=one, verb="DELETE")[0] == 204
                else:
                    assert call(port, notification, session=one)[0] == 202
                try:
                    active.result()
                except (ConnectionError, http.client.HTTPException):
                    pass
                else:
                    raise AssertionError("Cancelled request remained live")
                wait_metrics(port, "mcpguard_proxy_active_requests", 0)
            finally:
                HeldDocuments.release.set()


def replay_bounds(binary, env, docs, ops):
    with gateway_process(binary, docs, ops, env=env) as port:
        session = initialize(port)
        body = streaming_rpc(53)
        body["params"]["_meta"]["example.test/mode"] = "large"
        code, _, raw = call(port, body, session=session)
        assert code == 200
        events = sse_events(raw)
        assert len(events) == 186 and events[-1][1]["id"] == 53
        assert call(port, session=session, verb="GET",
                    changes={"Last-Event-ID": events[0][0]})[0] == 410


class LegacyDocuments(DocumentsHandler):
    calls = []
    closed = 0
    stateful = False
    created = []
    used = []
    deleted = []

    def send_legacy(self, obj, *, headers=None, streaming=False):
        wire = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(b"data: " + wire + b"\n\n" if streaming else wire)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request["method"]
        self.calls.append(method)
        assert self.headers.get("Mcp-Method") is None and self.headers.get("Mcp-Name") is None
        assert self.headers.get("Authorization") is None
        if method != "initialize":
            assert self.headers["MCP-Protocol-Version"] == VERSION
            token = self.headers.get("Mcp-Session-Id")
            if self.stateful:
                assert token in self.created and token not in self.deleted
                self.used.append((method, token))
            else:
                assert token is None
        if method == "notifications/initialized":
            assert "id" not in request
            self.send_response(202)
            self.end_headers()
            return
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            assert request["params"]["protocolVersion"] == VERSION
            reply["result"] = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                               "serverInfo": {"name": "legacy-fixture", "version": "1"}}
            needs_session = None
            if self.stateful:
                token = f"fixture-session-{len(self.created)+1}"
                self.created.append(token)
                needs_session = {"Mcp-Session-Id": token}
            self.send_legacy(reply, headers=needs_session)
        elif method == "tools/list":
            meta = request["params"].get("_meta", {})
            assert "io.modelcontextprotocol/protocolVersion" not in meta
            reply["result"] = {"tools": [{"name": "search", "inputSchema": {
                "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]
            }}]}
            self.send_legacy(reply)
        elif method == "tools/call":
            assert request["params"]["name"] == "search"
            reply["result"] = {"content": [], "structuredContent": {"hits": [{"id": "OLD-001"}]}}
            self.send_legacy(reply, streaming=True)
        else:
            raise AssertionError(("Unexpected outbound method", method))

    def do_DELETE(self):
        token = self.headers["Mcp-Session-Id"]
        assert self.stateful and token in self.created and token not in self.deleted
        self.deleted.append(token)
        assert self.headers["MCP-Protocol-Version"] == VERSION
        type(self).closed += 1
        self.send_response(204)
        self.end_headers()


class StatefulLegacyDocuments(LegacyDocuments):
    stateful = True


def outbound_cases(binary, env, temp):
    outbound = {**env, "MCPGUARD_DOCUMENTS_PROTOCOL": VERSION}
    LegacyDocuments.calls.clear()
    with documents_server(LegacyDocuments) as docs, gateway_process(binary, docs, env=outbound) as port:
        session = initialize(port)
        status, _, catalog = call(port, rpc("tools/list", 7), session=session)
        assert status == 200 and catalog["result"]["tools"][0]["name"] == "documents__search"
        status, _, wire = call(port, run_tool(8, query="闸门"), session=session)
        assert status == 200 and sse_events(wire)[-1][1]["result"]["structuredContent"]["hits"][0]["id"] == "OLD-001"
        assert "resultType" not in sse_events(wire)[-1][1]["result"]
        status, catalog = exchange(port, message("tools/list", 9))
        assert status == 200 and catalog["result"]["resultType"] == "complete"
        hint = message("tools/call", "mcpguard-init", name="documents__search", arguments={"query": "闸门"})
        status, wire = exchange(port, hint)
        assert status == 200
        result = json.loads(next(line[6:] for line in wire.splitlines() if line.startswith(b"data: ")))
        assert result["id"] == "mcpguard-init" and result["result"]["resultType"] == "complete"
        assert LegacyDocuments.calls == ["initialize", "notifications/initialized", "tools/list",
                                         "initialize", "notifications/initialized", "tools/call"] * 2

    with documents_server(StatefulLegacyDocuments) as docs, gateway_process(binary, docs, env=outbound) as port:
        session = initialize(port)
        old = call(port, run_tool(8, query="闸门"), session=session)
        new = exchange(port, message("tools/call", 9, name="documents__search", arguments={"query": "闸门"}))
        assert old[0] == new[0] == 200
        assert sse_events(old[2])[-1][1]["result"]["structuredContent"]["hits"][0]["id"] == "OLD-001"
        assert b'"resultType":"complete"' in new[1]
        for _ in range(100):
            if StatefulLegacyDocuments.closed == 2:
                break
            time.sleep(0.01)
        assert StatefulLegacyDocuments.deleted == StatefulLegacyDocuments.created
        assert len(StatefulLegacyDocuments.deleted) == 2
        created = StatefulLegacyDocuments.created
        assert StatefulLegacyDocuments.used == [
            (method, identifier) for identifier in created for method in ("notifications/initialized", "tools/call")]

    secure = {**outbound, "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
              "MCPGUARD_POLICY": str(ROOT / "configs/security.json"),
              "MCPGUARD_BASELINES": str(temp / "outbound.db")}
    with documents_server(LegacyDocuments) as docs, gateway_process(binary, docs, env=secure) as port:
        session = initialize(port, token=TOKEN)
        status, _, wire = call(port, run_tool(8, query="fixture"), session=session, token=TOKEN)
        assert status == 200
        assert sse_events(wire)[-1][1]["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"


def run(binary):
    with tempfile.TemporaryDirectory() as tmp, documents_server(DocumentsHandler) as docs, \
            documents_server(EventOperations) as ops, documents_server(StreamFixture) as stream_ops:
        temp = Path(tmp)
        env = {**env_for(temp / "unused", "off"), "MCPGUARD_LEGACY": "on"}
        protocol_cases(binary, env, docs, ops)
        safety_cases(binary, env, temp)
        cancellation(binary, env)
        replay_bounds(binary, env, docs, stream_ops)
        with gateway_process(binary, docs, env={**env, "MCPGUARD_LEGACY_TTL_SECONDS": "1"}) as port:
            session = initialize(port)
            time.sleep(1.08)
            assert call(port, rpc("ping", 2), session=session)[0] == 404
        outbound_cases(binary, env, temp)
    print("modern and legacy inbound, auth, session capacity/delete/expiry, scoped cancellation, bounded SSE replay and stateless and session-scoped outbound combinations passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    run(parser.parse_args().binary)
