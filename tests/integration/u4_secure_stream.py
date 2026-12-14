"""Exercise the response commit point with a real held SSE result."""
from contextlib import closing
import http.client
import json
from pathlib import Path
import select
import sys
import tempfile
import threading

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m3 import GOOD_RESULT, TOOL, MutableDocuments, state
from m4 import env_for
from u3_config import rejected
from u3_registry import TOKEN
from u3_snapshot import rpc


class GatedStream(MutableDocuments):
    entered = threading.Event()
    release = threading.Event()

    def fixture_reply(self, request_id, method, params):
        if method != "tools/call":
            return super().fixture_reply(request_id, method, params)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        progress = {"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": "fixture", "progress": 1}}
        self.wfile.write(b"data: " + json.dumps(progress).encode() + b"\n\n")
        self.entered.set()
        self.release.wait(2)
        final = {"jsonrpc": "2.0", "id": request_id, "result": {**self.payload, "resultType": "complete"}}
        self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")


def tool_call(port, request_id):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    request = message("tools/call", request_id, name=TOOL, arguments={"query": "fixture"})
    request["params"]["_meta"]["progressToken"] = "fixture"
    conn.request("POST", "/mcp", json.dumps(request), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": TOOL,
        "Authorization": "Bearer " + TOKEN, "Connection": "close"})
    return conn


def scenario(binary, root, upstream):
    policy, database, trace = (root / name for name in ("policy.json", "pins.db", "trace.jsonl"))
    policy.write_text(json.dumps({"secureStreamTools": [TOOL], "rules": [
        {"id": "filter_output", "scope": "output", "action": "DENY", "pattern": "fixture-block"}]}),
        encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database), "MCPGUARD_TRACE_LOG": str(trace)}
    rejected(binary, {**env, "MCPGUARD_SECURITY": "pattern"}, "0", str(upstream))
    with gateway_process(binary, upstream, env=env) as port:
        cases = [
            ("good", GOOD_RESULT, 200, None),
            ("blocked", {**GOOD_RESULT, "structuredContent": {"hit": "fixture-block"}}, 403, "filter_output"),
            ("limit", {**GOOD_RESULT, "structuredContent": {"hit": "x" * 17000}}, 403, "secure_result_limit"),
        ]
        for request_id, payload, status, reason in cases:
            state(data=payload)
            GatedStream.entered.clear()
            GatedStream.release.clear()
            with closing(tool_call(port, request_id)) as conn:
                try:
                    assert GatedStream.entered.wait(1.2)
                    assert rpc(port, "server/discover", token=TOKEN)[0] == 200
                    assert not select.select([conn.sock], [], [], 0.05)[0]
                finally:
                    GatedStream.release.set()
                reply = conn.getresponse()
                wire = reply.read()
                assert reply.status == status, (reply.status, wire[:500])
                if reason:
                    assert reply.getheader("Content-Type") == "application/json"
                    assert json.loads(wire)["error"]["data"]["reason"] == reason
                else:
                    assert reply.getheader("Content-Type") == "text/event-stream"
                    frames = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")]
                    assert len(frames) == 1 and frames[0]["id"] == request_id
    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    spans = [row["attributes"] for row in rows if row["event"] == "mcp.gateway.receive"
             and row["attributes"].get("mcp.stream.mode") == "secure_buffering"]
    assert len(spans) == 3
    assert [span["mcp.stream.events_released"] for span in spans] == [1, 0, 0]
    assert all(span["mcp.response.commit"] == "final" for span in spans)
    assert spans[-1]["mcp.stream.result_buffer_bytes"] > 16384


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(GatedStream) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Secure SSE validation, withheld progress, and commit point passed")
