"""Exercise approved parameter mirrors across both local HTTP hops."""
import base64
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u3_snapshot import write_version
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler


SCHEMA = {
    "type": "object", "required": ["query", "scope"], "additionalProperties": False,
    "properties": {
        "query": {"type": "string", "x-mcp-header": "Query"},
        "scope": {"type": "object", "required": ["active"], "additionalProperties": False,
                  "properties": {"active": {"type": "boolean", "x-mcp-header": "Active"},
                                 "limit": {"type": "integer", "x-mcp-header": "Limit"}}},
    },
}


class MirroredTool(DocumentsHandler):
    schema = SCHEMA
    business = []

    def dispatch(self, request):
        identity = request["id"]
        if request["method"] == "tools/list":
            self.reply(identity, result={"tools": [{"name": "search", "inputSchema": self.schema}]})
        else:
            names = {key.lower() for key in self.headers if key.lower().startswith("mcp-param-")}
            received = {key: self.headers.get_all(key) for key in names}
            self.business.append((identity, request["params"]["arguments"], received))
            self.reply(identity, result={"content": []})


def encoded(value):
    return "=?base64?" + base64.b64encode(value.encode()).decode("ascii") + "?="


async def sdk_call(port, name, auth):
    import httpx2
    from importlib.metadata import version
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers=auth, trust_env=False, timeout=8) as http:
        async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
            assert client.protocol_version == "2026-07-28"
            assert name in {tool.name for tool in (await client.list_tools()).tools}
            args = {"query": " café ", "scope": {"active": False, "limit": -17}}
            await client.call_tool(name, args)
            assert len(MirroredTool.business) == 1
            _, observed, headers = MirroredTool.business[0]
            assert observed == args and headers == {
                "mcp-param-query": [encoded(args["query"])], "mcp-param-active": ["false"], "mcp-param-limit": ["-17"],
            }
            print(json.dumps({"sdk": version("mcp"), "revision": client.protocol_version,
                              "business_calls": len(MirroredTool.business), "upstream_headers": headers}))


def verify(binary, directory, documents, operations, sdk=False):
    routes, baseline, policy = (directory / name for name in ("routes.json", "pins.sqlite", "policy.json"))
    write_version(routes, "A", entry("docs", documents, "search"), entry("ops", operations, "add"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes),
           "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy)}
    auth = {"Authorization": "Bearer " + TOKEN}
    name = "docs__search"

    def catalog(port):
        status, response = exchange(port, message("tools/list", "catalog"), auth)
        assert status == 200, response
        return {tool["name"]: tool for tool in response["result"]["tools"]}

    def call(port, identity, arguments, **headers):
        return exchange(port, message("tools/call", identity, name=name, arguments=arguments), {**auth, **headers})

    with gateway_process(binary, env=env) as port:
        assert name not in catalog(port)

    with gateway_process(binary, env={**env, "MCPGUARD_PARAM_HEADER_TOOL": name}) as port:
        assert name not in catalog(port)
        approval(binary, baseline, name, pins(baseline, "@registry/docs__search", 0)[1])
        if sdk:
            import asyncio
            asyncio.run(sdk_call(port, name, auth))
            return
        assert catalog(port)[name]["inputSchema"] == SCHEMA
        accepted = []
        for i, (query, wire, expected, limit) in enumerate((
            ("sample", "sample", "sample", 9007199254740991),
            ("café", encoded("café"), encoded("café"), -9007199254740991),
            (" padded ", encoded(" padded "), encoded(" padded "), None),
            ("=?base64?literal?=", encoded("=?base64?literal?="), encoded("=?base64?literal?="), None),
            ("two\nlines", encoded("two\nlines"), encoded("two\nlines"), None),
            ("sample", encoded("sample"), "sample", None),
            ("", "", "", None),
            ("界" * 85 + "a", encoded("界" * 85 + "a"), encoded("界" * 85 + "a"), None),
        )):
            identity = f"accepted-{i}"
            active = i % 2 == 0
            active_wire = "true" if active else "false"
            args = {"query": query, "scope": {"active": active}}
            outgoing = {"mcp-param-query": [expected], "mcp-param-active": [active_wire]}
            incoming = {"mcp-param-quERy": wire, "Mcp-Param-Active": active_wire}
            if limit is not None:
                args["scope"]["limit"] = limit
                outgoing["mcp-param-limit"] = [str(limit)]
                incoming["Mcp-Param-Limit"] = str(limit)
            status, response = call(port, identity, args, **incoming)
            assert status == 200 and response["id"] == identity, (status, response, identity)
            accepted.append((identity, args, outgoing))
        assert MirroredTool.business == accepted

        args = {"query": "sample", "scope": {"active": True}}
        rejected = 0
        for body, headers in (
            (args, {"Mcp-Param-Active": "true"}),
            (args, {"Mcp-Param-Query": "other", "Mcp-Param-Active": "true"}),
            (args, {"Mcp-Param-Query": "sample", "MCP-PARAM-query": "sample", "Mcp-Param-Active": "true"}),
            (args, {"Mcp-Param-Query": "=?base64?%%%?=", "Mcp-Param-Active": "true"}),
            (args, {"Mcp-Param-Query": "sample", "Mcp-Param-Active": "True"}),
            (args, {"Mcp-Param-Query": "sample", "Mcp-Param-Active": "true", "Mcp-Param-Unknown": "extra"}),
            (args, {"Mcp-Param-Query": "sample", "Mcp-Param-Active": "true", "Mcp-Param-Limit": "0"}),
            ({"query": "a" * 257, "scope": {"active": True}},
             {"Mcp-Param-Query": "a" * 257, "Mcp-Param-Active": "true"}),
            ({"query": "sample", "scope": {"active": True, "limit": 9007199254740992}},
             {"Mcp-Param-Query": "sample", "Mcp-Param-Active": "true", "Mcp-Param-Limit": "9007199254740992"}),
        ):
            rejected += 1
            status, response = call(port, f"rejected-{rejected}", body, **headers)
            assert (status, response.get("error", {}).get("code")) == (400, -32020), (status, response)
        assert MirroredTool.business == accepted

        for changed in (
            {"type": "string", "x-mcp-header": "NewQuery"},
            {"type": "string", "x-mcp-header": "aCtIvE"},
            {"type": "string", "x-mcp-header": "bad suffix"},
            {"type": "number", "x-mcp-header": "Query"},
            {"type": "array", "items": {"type": "string", "x-mcp-header": "Query"}},
        ):
            MirroredTool.schema = deepcopy(SCHEMA)
            MirroredTool.schema["properties"]["query"] = changed
            assert name not in catalog(port)
            status, _ = call(port, "changed-schema", args, **{"Mcp-Param-Query": "sample", "Mcp-Param-Active": "true"})
            assert status == 403
        assert MirroredTool.business == accepted
        print(f"{len(accepted)} mirrored calls, {rejected} header rejections, 5 schema changes blocked before business dispatch")


if __name__ == "__main__":
    with (tempfile.TemporaryDirectory() as directory, documents_server(MirroredTool) as documents,
          documents_server(OperationsHandler) as operations):
        verify(sys.argv[1], Path(directory), documents, operations, "--sdk" in sys.argv[2:])
