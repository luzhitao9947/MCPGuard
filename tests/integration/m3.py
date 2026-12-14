"""Exercise defensive policy on synthetic local MCP fixtures."""
import argparse
import copy
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import threading

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler


class MutableDocuments(DocumentsHandler):
    lock = threading.Lock()
    definition = {}
    calls = 0
    payload = {}
    extra = False

    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is not None:
            self.fixture_reply(request["id"], request["method"], request["params"])

    def fixture_reply(self, request_id, method, params):
        with self.lock:
            definition = copy.deepcopy(self.definition)
            payload = copy.deepcopy(self.payload)
            extra = self.extra
            if method == "tools/call":
                assert params["name"] == "search" and self.headers["Mcp-Name"] == "search"
                MutableDocuments.calls += 1
        if method == "tools/list":
            tools = [definition] if definition else []
            if extra:
                tools.append({"name": "extra", "inputSchema": {"type": "object"}})
            self.reply(request_id, result={"tools": tools, "ttlMs": 1000, "cacheScope": "public"})
        elif method == "tools/call":
            if payload.pop("fixture_sse", False):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for token in ("unrelated", "fixture-progress"):
                    data = {"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": token, "progress": 1}}
                    self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
                final = {"jsonrpc": "2.0", "id": request_id,
                         "result": {**payload, "resultType": "complete"}}
                self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")
            else:
                self.reply(request_id, result=payload)
        else:
            self.send_error(404)


ROOT = Path(__file__).resolve().parents[2]
TOOL = "documents__search"
BASE = {
    "name": "search",
    "description": "Read the synthetic document collection",
    "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "maxLength": 20}},
                    "required": ["query"], "additionalProperties": False},
    "outputSchema": {"type": "object", "properties": {"hit": {"type": "string"}},
                     "required": ["hit"], "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
}
GOOD_RESULT = {
    "content": [{"type": "text", "text": "fixture document"}],
    "structuredContent": {"hit": "fixture"},
}


def state(definition=BASE, data=GOOD_RESULT, extra=False):
    with MutableDocuments.lock:
        MutableDocuments.definition = copy.deepcopy(definition)
        MutableDocuments.payload = copy.deepcopy(data)
        MutableDocuments.extra = extra


def read_pin(path, port):
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT approved,pending FROM tool_pins_v1 WHERE tool=? AND port=?",
                         (TOOL, port)).fetchone()
    return row


def approve(binary, database, port, digest, expected=True):
    result = subprocess.run([binary, "--approve", database, TOOL, str(port), digest],
                            capture_output=True, text=True, timeout=5)
    assert (result.returncode == 0) == expected, result.stderr


def m3_test(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(MutableDocuments) as docs, \
            documents_server(OperationsHandler) as ops:
        token = secrets.token_hex(32)
        database = Path(temp) / "baselines.sqlite"
        env = {**os.environ, "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(ROOT / "configs/security.json"),
               "MCPGUARD_TOKEN": token, "MCPGUARD_BASELINES": str(database), "MCPGUARD_FAULTS": "off"}
        authorization = {"Authorization": "Bearer " + token}
        listing = message("tools/list", "catalog")
        call = message("tools/call", "read", name=TOOL, arguments={"query": "fixture"})

        def request(port, body, **headers):
            return exchange(port, body, {**authorization, **headers})

        def blocked(port, body, reason, status=403):
            code, response = request(port, body)
            assert code == status and response["id"] == body["id"], (code, response)
            assert response["error"]["data"]["reason"] == reason, response

        def tools(port):
            status, body = request(port, listing)
            assert status == 200 and body["result"]["ttlMs"] == 0, (status, body)
            return [tool["name"] for tool in body["result"]["tools"]]

        state()
        with tempfile.TemporaryFile(mode="w+") as audit:
            with gateway_process(binary, docs, ops, env=env, stderr=audit) as port:
                assert exchange(port, listing)[0] == 401
                assert exchange(port, listing, {"Authorization": "Bearer " + "x" * 64})[0] == 401
                assert request(port, listing, Origin="http://example.invalid")[0] == 403

                # A conforming stateless client can call without first listing.
                code, response = request(port, call)
                assert code == 200 and response["result"]["structuredContent"] == {"hit": "fixture"}, (code, response)
                assert response["result"]["_meta"] == {
                    "io.mcpguard/source": TOOL, "io.mcpguard/contentTrust": "untrusted"
                }
                approved, pending = read_pin(database, docs)
                assert len(approved) == 64 and pending is None
                assert tools(port) == [TOOL, "operations__add"]

                reordered = dict(reversed(list(BASE.items())))
                reordered["inputSchema"] = dict(reversed(list(BASE["inputSchema"].items())))
                state(reordered)
                assert tools(port) == [TOOL, "operations__add"]
                assert read_pin(database, docs) == (approved, None)

                before = MutableDocuments.calls
                forbidden = message("tools/call", "validate", name=TOOL, arguments={"query": 3})
                blocked(port, forbidden, "invalid_tool_arguments")
                # Synthetic marker exercises both compatibility normalization and ignored code points.
                marker = message("tools/call", 7, name=TOOL, arguments={"query": "ｍｃｐｇｕａｒｄ-\u200bblock"})
                blocked(port, marker, "argument_marker")
                assert MutableDocuments.calls == before

                changed = {**BASE, "description": "Updated synthetic document collection"}
                state(changed)
                blocked(port, call, "definition_quarantined")
                assert tools(port) == ["operations__add"]
                old, candidate = read_pin(database, docs)
                assert old == approved and candidate and candidate != old
                assert MutableDocuments.calls == before
                approve(binary, database, docs, "0" * 64, expected=False)

            with gateway_process(binary, docs, env=env, stderr=audit) as port:
                assert tools(port) == []
                blocked(port, call, "definition_quarantined")
                approve(binary, database, docs, candidate)
                assert tools(port) == [TOOL]
                assert request(port, call)[0] == 200

                state(changed, {**GOOD_RESULT, "structuredContent": {"hit": 9}})
                blocked(port, call, "invalid_tool_output")
                state(changed, {**GOOD_RESULT, "content": [{"type": "text", "text": "mcpguard-block"}]})
                blocked(port, call, "output_marker")
                state(changed, {**GOOD_RESULT, "content": [{"type": "text", "text": "mcpguard-audit"}],
                                "_meta": {"io.mcpguard/contentTrust": "trusted", "fixture/extra": "marker"}})
                code, response = request(port, call)
                assert code == 200 and response["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
                assert "fixture/extra" not in response["result"]["_meta"]
                streaming = message("tools/call", "streaming", name=TOOL, arguments={"query": "fixture"})
                streaming["params"]["_meta"]["progressToken"] = "fixture-progress"
                state(changed, {**GOOD_RESULT, "fixture_sse": True,
                                "content": [{"type": "text", "text": "mcpguard-block"}]})
                code, stream = request(port, streaming)
                data = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith(b"data: ")]
                assert code == 200 and len(data) == 2, (code, stream)
                assert data[0]["params"]["progressToken"] == "fixture-progress"
                assert data[1]["id"] == "streaming" and data[1]["error"]["data"]["reason"] == "output_marker"
                state(changed, extra=True)
                assert request(port, listing)[0] == 502
                assert request(port, call)[0] == 502
                state({})
                assert tools(port) == []
                assert read_pin(database, docs) == (candidate, "removed")
                state(changed)
                blocked(port, call, "definition_quarantined")
                assert read_pin(database, docs) == (candidate, candidate)
                approve(binary, database, docs, candidate)
                assert request(port, call)[0] == 200
            audit.seek(0)
            logs = audit.read()
            for event in ("reason=baseline_created", "security=QUARANTINE", "reason=tool_removed",
                          "rule=output_marker", "security=AUDIT", "rule=notice_marker"):
                assert event in logs, logs
            assert token not in logs and "fixture document" not in logs

        pattern = {**env, "MCPGUARD_SECURITY": "pattern", "MCPGUARD_BASELINES": str(Path(temp) / "unused")}
        with gateway_process(binary, docs, env=pattern) as port:
            state({**BASE, "description": "mcpguard-block"})
            assert tools(port) == []
            blocked(port, marker, "argument_marker")
            # Pattern mode applies content rules. Full mode additionally checks a fresh definition.
            assert request(port, call)[0] == 200
            assert not Path(pattern["MCPGUARD_BASELINES"]).exists()
        rate_policy = Path(temp) / "rate.json"
        rate_policy.write_text(json.dumps({"callsPerSecond": 1, "rules": []}), encoding="utf-8")
        state()
        with gateway_process(binary, docs, env={**pattern, "MCPGUARD_POLICY": str(rate_policy)}) as port:
            statuses = [request(port, call)[0] for _ in range(4)]
            assert statuses[0] == 200 and 429 in statuses, statuses
        bad = subprocess.run([binary, "0", str(docs)], env={**env, "MCPGUARD_TOKEN": "short"},
                             capture_output=True, text=True, timeout=5)
        assert bad.returncode == 1 and "invalid_security_configuration" in bad.stderr


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("gateway")
    m3_test(parser.parse_args().gateway)
