"""Optional official Python SDK 1.26.0 wire test."""
import argparse
import asyncio
from contextlib import contextmanager
from importlib.metadata import version
import json
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from m1 import documents_server, gateway_process
from m4 import env_for


async def run_client(url, expected):
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        async with streamable_http_client(url, http_client=client) as (rx, tx, get_session_id):
            async with ClientSession(rx, tx) as session:
                initialized = await session.initialize()
                assert initialized.protocolVersion == "2025-11-25"
                listed = await session.list_tools()
                assert "documents__search" in {tool.name for tool in listed.tools}
                answer = await session.call_tool("documents__search", {"query": "\u95f8\u95e8"})
                assert not answer.isError, answer.model_dump()
                payload = answer.structuredContent
                if payload is None:
                    assert len(answer.content) == 1 and answer.content[0].type == "text", answer.model_dump()
                    payload = json.loads(answer.content[0].text)
                assert payload["hits"][0]["id"] == expected
                session_id = get_session_id()
                assert session_id
        # The independent SDK closes its downstream stateful session with DELETE.
        response = await client.post(url,
            headers={"Mcp-Session-Id": session_id, "MCP-Protocol-Version": "2025-11-25",
                     "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 17, "method": "ping"})
        assert response.status_code == 404, response.text


def serve(port, stateless):
    server = FastMCP("u2-sdk-fixture", host="127.0.0.1", port=port,
                     stateless_http=stateless, json_response=False)
    @server.tool()
    def search(query: str) -> dict:
        return {"hits": [{"id": "SDK-001"}]}
    server.run(transport="streamable-http")


@contextmanager
def sdk_server(stateless):
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    command = [sys.executable, __file__, "--serve", str(port)]
    if stateless:
        command.append("--stateless")
    with tempfile.TemporaryFile(mode="w+") as log, subprocess.Popen(
            command, stdout=log, stderr=log, text=True) as process:
        try:
            ready_by = time.monotonic() + 15
            while time.monotonic() < ready_by and process.poll() is None:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("SDK fixture did not start")
            yield port
        except BaseException:
            log.seek(0)
            print(log.read(), file=sys.stderr)
            raise
        finally:
            process.terminate()
            process.wait(timeout=8)


def end_to_end(binary):
    env = {**env_for("/tmp/unused", "off"), "MCPGUARD_LEGACY": "on"}
    with documents_server() as docs, gateway_process(binary, docs, env=env) as port:
        asyncio.run(run_client(f"http://127.0.0.1:{port}/mcp/legacy", "DOC-001"))
    print("SDK client -> C gateway -> modern fixture: initialize, list, call and DELETE")
    for stateless in (True, False):
        with sdk_server(stateless) as docs, gateway_process(binary, docs,
                env={**env, "MCPGUARD_DOCUMENTS_PROTOCOL": "2025-11-25"}) as port:
            asyncio.run(run_client(f"http://127.0.0.1:{port}/mcp/legacy", "SDK-001"))
        print(f"SDK client -> C gateway -> SDK legacy server: stateless={stateless}, list and SSE call")


if __name__ == "__main__":
    assert version("mcp") == "1.26.0"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?")
    parser.add_argument("--gateway")
    parser.add_argument("--serve", type=int)
    parser.add_argument("--stateless", action="store_true")
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, args.stateless)
    elif args.gateway:
        end_to_end(args.gateway)
    elif args.url:
        asyncio.run(run_client(args.url, "DOC-001"))
        print("Official MCP Python SDK 1.26.0 client verified")
    else:
        parser.error("Specify a URL or --gateway")
