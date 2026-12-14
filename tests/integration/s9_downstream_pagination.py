"""Exercise scoped downstream cursor replay, invalidation and bounded capacity."""
import argparse
import asyncio
import json
from pathlib import Path
import signal
import tempfile
from time import sleep

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from m4 import env_for
from s2_principals import ALPHA, BETA, principal, write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, pins
from u3_revocation import revoke


class Catalog(DocumentsHandler):
    definitions = ("first", "second", "third", "hidden")
    requests = []

    def dispatch(self, request):
        assert request["method"] == "tools/list"
        type(self).requests.append(request["params"].get("cursor"))
        self.reply(request["id"], result={"tools": [{"name": name, "inputSchema": {"type": "object"}}
                                                  for name in self.definitions]})


async def verify_sdk(port):
    from importlib.metadata import version
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": "Bearer " + ALPHA}
    async with httpx2.AsyncClient(headers=headers, trust_env=False) as http:
        async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
            first = await client.list_tools()
            assert [tool.name for tool in first.tools] == ["catalog__first"] and first.next_cursor
            second = await client.list_tools(cursor=first.next_cursor)
            assert [tool.name for tool in second.tools] == ["catalog__hidden"] and second.next_cursor is None
    return {"sdk": version("mcp"), "pages": 2, "last_cursor_omitted": True}


def verify(binary, output, root, peer, sdk=False):
    startup, candidate, policy, revoked = (output / filename for filename in
                                          ("startup.json", "candidate.json", "policy.json", "revoke.json"))
    database = root / "pins.sqlite"

    def config(version, alpha):
        return {"schema_version": 2, "config_version": version,
                "upstreams": [{"id": "catalog", "port": peer, "protocol": VERSION, "tools": list(Catalog.definitions)}],
                "authorization": {"authorization_generation": version, "principals": [
                    principal("caller-a", "tenant-a", ALPHA, ["catalog__" + tool for tool in alpha], False),
                    principal("caller-b", "tenant-b", BETA, ["catalog__second", "catalog__hidden"], False)]}}

    write(startup, config("initial", ("first", "second", "third")))
    write(candidate, config("next", ("first", "second", "hidden")))
    write(revoked, ["catalog__second"])
    write(policy, {"rules": []})
    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
           "MCPGUARD_ROUTE_CONFIG": str(startup), "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite"), "MCPGUARD_REVOKE": str(revoked),
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database), "MCPGUARD_METRICS": "on",
           "MCPGUARD_DOWNSTREAM_PAGE_SIZE": "1"}

    def listing(port, identity, token=ALPHA, **params):
        return exchange(port, message("tools/list", identity, **params), {"Authorization": "Bearer " + token})

    def names(body):
        return [item["name"] for item in body["tools"]]

    def invalid(port, cursor, token=ALPHA):
        status, body = listing(port, "invalid", token, cursor=cursor)
        assert status == 400 and body["error"]["code"] == -32602, (status, body)

    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
        assert listing(port, "enroll")[0] == 200
        for name in Catalog.definitions:
            registered = "catalog__" + name
            approval(str(binary), database, registered, pins(database, "@registry/" + registered, 0)[1])
        status, response = listing(port, "first")
        assert status == 200 and response["id"] == "first"
        first = response["result"]
        assert names(first) == ["catalog__first"] and first["cacheScope"] == "private" and first["ttlMs"] == 0
        cursor = first["nextCursor"]
        upstream_calls = len(Catalog.requests)
        invalid(port, cursor, BETA)
        invalid(port, "not-issued")
        status, response = listing(port, "second", cursor=cursor)
        assert status == 200 and response["id"] == "second"
        second = response["result"]
        assert names(second) == ["catalog__second"]
        status, replay = listing(port, "repeat", cursor=cursor)
        assert status == 200 and replay["result"] == second
        status, response = listing(port, "third", cursor=second["nextCursor"])
        assert status == 200 and names(response["result"]) == ["catalog__third"] and "nextCursor" not in response["result"]
        assert len(Catalog.requests) == upstream_calls

        assert listing(port, "second-snapshot")[0] == 200
        assert listing(port, "capacity-exhausted")[0] == 503
        assert listing(port, "independent-tenant", BETA)[0] == 200
        sleep(5.1)
        invalid(port, cursor)
        status, previous = listing(port, "before-publish")
        assert status == 200
        change(port, pid, signal.SIGHUP, "published")
        invalid(port, previous["result"]["nextCursor"])
        status, current = listing(port, "before-revoke")
        assert status == 200
        revoke(port, pid, "published")
        invalid(port, current["result"]["nextCursor"])
        status, current = listing(port, "after-revoke")
        assert status == 200 and names(current["result"]) == ["catalog__first"]
        status, final = listing(port, "last", cursor=current["result"]["nextCursor"])
        assert status == 200 and names(final["result"]) == ["catalog__hidden"]
        assert "nextCursor" not in final["result"]
        durable_cursor = current["result"]["nextCursor"]
    with gateway_process(str(binary), env=env) as port:
        invalid(port, durable_cursor)
        if sdk:
            write(output / "sdk.json", asyncio.run(verify_sdk(port)))
    assert all(cursor is None for cursor in Catalog.requests)

    report = {"gateway_sha256": digest(binary), "stable_retry": True, "continuation_upstream_calls": 0,
              "foreign_tenant_rejected": True, "capacity_503": True, "expired_cursor_rejected": True,
              "publication_and_revocation_invalidated": True, "restart_invalidated": True}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--sdk", action="store_true")
    args = cli.parse_args()
    with (tempfile.TemporaryDirectory(prefix="s9-cursor-") as temp, documents_server(Catalog) as peer):
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root, peer, args.sdk)
