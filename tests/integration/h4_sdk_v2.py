"""Drive paginated tools and state-only continuation with the official modern Python client."""
import argparse
import asyncio
from importlib.metadata import version
import json
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ElicitResult

from m1 import documents_server, gateway_process
from m4 import env_for
from h4_pagination import Paged, listing
from h4_mrtr import APPROVED_URL, Continuation
from u3_multitool import approval, multi_entry
from u3_registry import TOKEN, entry, pins, publish
from tools.v2_archive import sha


async def official(port, forms, urls):
    url = f"http://127.0.0.1:{port}/mcp"
    prompts = []
    requested_urls = []

    async def confirm(context, params):
        if params.mode == "url":
            assert str(params.url) == APPROVED_URL
            requested_urls.append(str(params.url))
            return ElicitResult(action="accept")
        prompts.append(params.message)
        return ElicitResult(action="accept", content={"confirmed": True})

    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + TOKEN}, trust_env=False, timeout=8) as http:
        async with Client(streamable_http_client(url, http_client=http), input_required_max_rounds=3,
                          elicitation_callback=confirm if forms or urls else None) as client:
            assert client.protocol_version == "2026-07-28", client.protocol_version
            catalog = await client.list_tools()
            assert {item.name for item in catalog.tools} == {"docs__search", "reader__summary"}
            assert Paged.seen[-3][1] is None and [cursor for _, cursor in Paged.seen[-2:]] == ["", "opaque\x00β"]
            result = await client.call_tool("docs__search", {"query": "status"})
            assert result.model_dump(by_alias=True)["structuredContent"]["continued"] is True
            assert len(Continuation.business) == 2 and Continuation.business[0] != Continuation.business[1]
            if forms:
                result = await client.call_tool("docs__search", {"query": "with-input-requests"})
                assert result.model_dump(by_alias=True)["structuredContent"]["continued"] is True
                assert prompts == ["Synthetic local confirmation"] and len(Continuation.accepted) == 1
            if urls:
                result = await client.call_tool("docs__search", {"query": "with-approved-url"})
                assert result.model_dump(by_alias=True)["structuredContent"]["continued"] is True
                assert requested_urls == [APPROVED_URL] and Continuation.received_state[-1] is None
            mixed = forms and urls
            if mixed:
                result = await client.call_tool("docs__search", {"query": "mixed-inputs"})
                assert result.model_dump(by_alias=True)["structuredContent"]["continued"] is True
                assert prompts == ["Synthetic local confirmation"] * 2 and requested_urls == [APPROVED_URL] * 2
                assert set(Continuation.accepted[-1]) == {"confirm", "review"}
            return {"sdk": version("mcp"), "revision": client.protocol_version, "tools": [item.name for item in catalog.tools],
                    "mrtr_rpc_ids": Continuation.business, "tool_result": "continued", "form_callback_count": len(prompts),
                    "url_callback_count": len(requested_urls), "url_navigation_attempted": False, "mixed_input_request": mixed,
                    "upstream_page_count": len(Paged.seen[-3:])}


def run(binary, output, forms=False, urls=False):
    output.mkdir()
    routes, policy, database, trace = (output / leaf for leaf in ("routes.json", "policy.json", "pins.sqlite", "trace.jsonl"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    Continuation.business.clear()
    Continuation.accepted.clear()
    Continuation.received_state.clear()
    Paged.seen.clear()
    Paged.variant = "valid"
    with documents_server(Continuation) as docs, documents_server(Paged) as reader:
        publish(routes, entry("docs", docs), multi_entry(reader))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(database),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_CATALOG_PAGES": "3", "MCPGUARD_MRTR_TOOL": "docs__search", "MCPGUARD_TRACE_LOG": str(trace)}
        if forms:
            env["MCPGUARD_MRTR_FORMS"] = "on"
        if urls:
            env["MCPGUARD_MRTR_URL"] = APPROVED_URL
        with gateway_process(str(binary), env=env) as port:
            assert listing(port, "approval-fixture", TOKEN)[0] == 200
            for tool in ("docs__search", "reader__summary"):
                approval(str(binary), database, tool, pins(database, "@registry/" + tool, 0)[1])
            report = asyncio.run(official(port, forms, urls))
    (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (output / "manifest.json").write_text(json.dumps({"gateway_sha256": sha(binary), "probe_sha256": sha(Path(__file__)),
        "sha256": {name: sha(output / name) for name in ("routes.json", "policy.json", "trace.jsonl", "report.json")}}, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--forms", action="store_true")
    cli.add_argument("--urls", action="store_true")
    args = cli.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output.resolve(), args.forms, args.urls)))
