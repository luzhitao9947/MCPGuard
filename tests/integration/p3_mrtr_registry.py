"""Verify modern MRTR quotas and ticket binding with two tools and two credentials."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from h2_telemetry_retention import wait
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_revocation import revoke
from u3_snapshot import write_version
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler

SECOND = "sample-second-mcp-tenant-credential"


class Handler(DocumentsHandler):
    def dispatch(self, request):
        if request["method"] != "tools/call":
            return super().dispatch(request)
        args = request["params"]
        self.business.append((request["id"], args.get("requestState")))
        if args["arguments"]["query"] == "held":
            self.entered.set()
            self.resume.wait(5)
            return
        if "requestState" not in args or (args["arguments"]["query"] == "chain" and args["requestState"].endswith("-1")):
            state = self.identity + ("-2" if "requestState" in args else "-1")
            payload = json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                 "result": {"resultType": "input_required", "requestState": state}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            assert args["requestState"] in (self.identity + "-1", self.identity + "-2")
            self.reply(request["id"], result={"content": [], "structuredContent": {"continued": True}})


class Left(Handler):
    identity, business = "left", []
    entered, resume = Event(), Event()


class Right(Handler):
    identity, business = "right", []


def auth(token=TOKEN):
    return {"Authorization": "Bearer " + token}


def verify(port, pid, revoke_file):
    def call(identity, tool="left__search", token=TOKEN, state=None, query="same"):
        fields = {"name": tool, "arguments": {"query": query}}
        if state is not None:
            fields["requestState"] = state
        return exchange(port, message("tools/call", identity, **fields), auth(token))

    def handle(identity, **options):
        status, reply = call(identity, **options)
        assert status == 200 and reply["result"]["resultType"] == "input_required", (status, reply)
        ticket = reply["result"]["requestState"]
        assert re_hex(ticket)
        return ticket

    first = handle("left-primary")
    assert call("individual-cap")[0] == 403
    second = handle("left-secondary", token=SECOND)
    third = handle("right-secondary", tool="right__search", token=SECOND)
    assert call("global-cap", tool="right__search")[0] == 403
    assert all(identity != "individual-cap" for identity, _ in Left.business)
    assert all(identity != "global-cap" for identity, _ in Right.business)
    before = len(Left.business) + len(Right.business)
    assert call("wrong-credential", token=SECOND, state=first)[0] == 400
    assert call("wrong-tool", tool="right__search", state=first)[0] == 400
    assert call("unknown-credential", token="other-fake-token-not-authorized", state=first)[0] == 401
    assert len(Left.business) + len(Right.business) == before
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: call(f"consume-{i}", state=first)[0], range(2)))
    assert sorted(results) == [200, 400]
    assert sum(state == "left-1" for _, state in Left.business) == 1
    assert call("finish-secondary", token=SECOND, state=second)[0] == 200
    assert call("finish-right", tool="right__search", token=SECOND, state=third)[0] == 200

    left = handle("left-chain", query="chain")
    assert call("tool-round-cap", state=left, query="chain")[0] == 403
    right = handle("right-chain", tool="right__search", query="chain")
    continued = handle("right-round-2", tool="right__search", query="chain", state=right)
    assert call("right-complete", tool="right__search", query="chain", state=continued)[0] == 200
    expired = handle("deadline", tool="right__search")
    time.sleep(1.25)
    before = len(Right.business)
    assert call("late", tool="right__search", state=expired)[0] == 400
    assert len(Right.business) == before
    request = message("tools/call", "disconnect", name="left__search", arguments={"query": "held"})
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as http:
            http.request("POST", "/mcp", json.dumps(request), {**auth(), "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "tools/call", "Mcp-Name": "left__search"})
            assert Left.entered.wait(3)
            assert call("active-cap")[0] == 403
        recovered = wait(lambda: (result[1]["result"]["requestState"]
                                  if (result := call("after-disconnect"))[0] == 200 else None))
        assert call("finish-after-disconnect", state=recovered)[0] == 200
        assert sum(identity == "after-disconnect" for identity, _ in Left.business) == 1
    finally:
        Left.resume.set()
    old = handle("snapshot-ticket", tool="right__search")
    change(port, pid, signal.SIGHUP, "published")
    assert call("stale-snapshot", tool="right__search", state=old)[0] == 400
    left = handle("revoke-ticket")
    right = handle("other-before-revoke", tool="right__search")
    revoke_file.write_text('["left__search"]', encoding="utf-8")
    revoke(port, pid, "published")
    before = len(Left.business) + len(Right.business)
    assert call("revoked-ticket", state=left)[0] == 403
    assert call("cleared-on-revoke", tool="right__search", state=right)[0] == 400
    assert len(Left.business) + len(Right.business) == before
    fresh = handle("other-after-revoke", tool="right__search")
    assert call("other-remains-available", tool="right__search", state=fresh)[0] == 200
    return {"concurrent_statuses": sorted(results), "left_business": Left.business, "right_business": Right.business}


def re_hex(ticket):
    return len(ticket) == 32 and all(c in "0123456789abcdef" for c in ticket)


async def verify_sdk(port):
    from importlib.metadata import version
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async def call(name, token):
        async with httpx2.AsyncClient(headers=auth(token), trust_env=False) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
                assert client.protocol_version == "2026-07-28"
                assert {tool.name for tool in (await client.list_tools()).tools} == {"left__search", "right__search"}
                result = await client.call_tool(name, {"query": "same"})
                assert result.model_dump(by_alias=True)["structuredContent"] == {"continued": True}
                return name
    completed = await asyncio.gather(call("left__search", TOKEN), call("right__search", SECOND))
    assert sorted(completed) == ["left__search", "right__search"]
    assert len(Left.business) == len(Right.business) == 2
    return {"sdk": version("mcp"), "completions": completed, "left_business": Left.business, "right_business": Right.business}


def run(binary, root, sdk):
    routes, database, rule_file, policy, update, state, revoke_file = (root / name for name in
        ("routes.json", "pins.sqlite", "mrtr.json", "policy.json", "update.json", "state.sqlite", "revoke.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    configuration = {"pending": 3, "tools": [
        {"tool": "left__search", "pending": 2, "per_client": 1, "rounds": 1},
        {"tool": "right__search", "pending": 2, "per_client": 2, "rounds": 2, "ttl_ms": 5000, "operation_ms": 1200},
    ]}
    rule_file.write_text(json.dumps(configuration), encoding="utf-8")
    with documents_server(Left) as left, documents_server(Right) as right:
        bindings = (entry("left", left), entry("right", right))
        write_version(routes, "A", *bindings)
        write_version(update, "B", *bindings)
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(database),
               "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_ROUTE_RELOAD": str(update), "MCPGUARD_ROUTE_STATE": str(state),
               "MCPGUARD_REVOKE": str(revoke_file), "MCPGUARD_METRICS": "on",
               "MCPGUARD_MRTR_CONFIG": str(rule_file),
               "MCPGUARD_CLIENT_TOKEN_SHA256": hashlib.sha256(SECOND.encode()).hexdigest()}
        rejection = subprocess.run([binary, "0"], timeout=20, capture_output=True,
            env={**env, "MCPGUARD_PARAM_HEADER_TOOL": "left__search"})
        assert rejection.returncode != 0 and b"MRTR requires valid opt-in" in rejection.stderr
        with gateway_process(binary, env=env, include_pid=True) as (port, pid):
            assert exchange(port, message("tools/list", "prepare"), auth())[0] == 200
            for name in ("left__search", "right__search"):
                approval(binary, database, name, pins(database, "@registry/" + name, 0)[1])
            return asyncio.run(verify_sdk(port)) if sdk else verify(port, pid, revoke_file)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcpguard-p3-") as tmp:
        print(json.dumps(run(sys.argv[1], Path(tmp), "--sdk" in sys.argv[2:])))
