"""Exercise bounded local catalog notifications on real MCP SSE streams."""
import asyncio
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_revocation import revoke
from u3_snapshot import write_version
from agents.deterministic import VERSION, exchange, message

CLIENTS = [TOKEN, *(f"subscription-test-principal-{i}-fixture" for i in range(4))]
META = "io.modelcontextprotocol/subscriptionId"


def auth(token=TOKEN):
    return {"Authorization": "Bearer " + token}


@contextmanager
def listen(port, identity, token=TOKEN, notifications=None):
    headers = {**auth(token), "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": "subscriptions/listen"}
    args = message("subscriptions/listen", identity, notifications=notifications or {"toolsListChanged": True})
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
        client.request("POST", "/mcp", json.dumps(args), headers)
        with closing(client.getresponse()) as response:
            yield response


def parse_event(response):
    while line := response.readline():
        if line.startswith(b"data: "):
            wire = json.loads(line[6:])
            assert response.readline() in (b"\n", b"\r\n")
            return wire
    return None


def acknowledged(response, identity):
    assert response.status == 200 and response.getheader("Content-Type") == "text/event-stream"
    event = parse_event(response)
    assert event["method"] == "notifications/subscriptions/acknowledged"
    assert event["params"] == {"_meta": {META: identity}, "notifications": {"toolsListChanged": True}}


def changed(response, identity):
    event = parse_event(response)
    assert event["method"] == "notifications/tools/list_changed" and event["params"]["_meta"][META] == identity


def verify(port, pid, revoke_file):
    discover = exchange(port, message("server/discover", "discover"), auth())
    assert discover[0] == 200 and discover[1]["result"]["capabilities"]["tools"]["listChanged"]
    with listen(port, "unauthorized", "another-unregistered-fixture-token") as denied:
        assert denied.status == 401
    with listen(port, "invalid-filter", notifications={"resourcesListChanged": True}) as denied:
        assert denied.status == 400

    with ExitStack() as stack:
        subscriptions = []
        for client in range(4):
            for index in range(2):
                identity = f"subscription-{client}-{index}"
                response = stack.enter_context(listen(port, identity, CLIENTS[client]))
                if identity != "subscription-3-1":
                    acknowledged(response, identity)
                else:
                    assert response.status == 200
                subscriptions.append((identity, response))
            if client == 0:
                with listen(port, "per-client-full") as denied:
                    assert denied.status == 503
        with listen(port, "global-full", CLIENTS[4]) as denied:
            assert denied.status == 503
        call = message("tools/call", "normal", name="docs__search", arguments={"query": "闸门"})
        assert exchange(port, call, auth())[0] == 200
        change(port, pid, signal.SIGHUP, "published")
        for identity, response in subscriptions[:-1]:
            changed(response, identity)
        revoke_file.write_text('["docs__search"]', encoding="utf-8")
        revoke(port, pid, "published")
        for identity, response in subscriptions[:-1]:
            changed(response, identity)
            assert parse_event(response)["id"] == identity
            assert parse_event(response) is None
        assert exchange(port, call, auth())[0] == 403
    with listen(port, "cancelled") as response:
        acknowledged(response, "cancelled")
    with listen(port, "after-cancel") as response, listen(port, "second-after-cancel") as second:
        acknowledged(response, "after-cancel")
        acknowledged(second, "second-after-cancel")
        assert parse_event(response)["id"] == "after-cancel"
        assert parse_event(response) is None
    return {"simultaneous_subscribers": 8, "active_tool_succeeded": True, "not_reading_subscriber": True,
            "published_notifications_read": 7, "revoke_ended_streams": 7, "idle_deadline_closed": True}


async def verify_sdk(port, pid):
    from importlib.metadata import version
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers=auth(), trust_env=False) as http:
        async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
            async with client.listen(tools_list_changed=True) as subscription:
                await asyncio.to_thread(change, port, pid, signal.SIGHUP, "published")
                event = await asyncio.wait_for(anext(aiter(subscription)), timeout=5)
                assert type(event).__name__ == "ToolsListChanged"
                return {"sdk": version("mcp"), "notification": type(event).__name__}


def run(binary, root, upstream, sdk):
    routes, update, state, policy, pins_db, revoke_file = (root / name for name in
        ("routes.json", "update.json", "state.sqlite", "policy.json", "pins.sqlite", "revocations.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    write_version(routes, "A", entry("docs", upstream))
    write_version(update, "B", entry("docs", upstream))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_ROUTE_STATE": str(state),
           "MCPGUARD_ROUTE_RELOAD": str(update), "MCPGUARD_REVOKE": str(revoke_file), "MCPGUARD_METRICS": "on",
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy),
           "MCPGUARD_BASELINES": str(pins_db), "MCPGUARD_SUBSCRIPTIONS": "on", "MCPGUARD_SUBSCRIPTION_SECONDS": "4",
           "MCPGUARD_CLIENT_TOKEN_SHA256": ",".join(sha256(token.encode()).hexdigest() for token in CLIENTS[1:])}
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert exchange(port, message("tools/list", "approve"), auth())[0] == 200
        approval(binary, pins_db, "docs__search", pins(pins_db, "@registry/docs__search", 0)[1])
        return asyncio.run(verify_sdk(port, pid)) if sdk else verify(port, pid, revoke_file)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcpguard-p7-") as tmp, documents_server() as upstream:
        print(json.dumps(run(sys.argv[1], Path(tmp), upstream, "--sdk" in sys.argv[2:])))
