"""Exercise opaque cursors and all-page validation through real modern MCP peers."""
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler


class Paged(DocumentsHandler):
    variant = "valid"
    seen = []
    business = []

    def dispatch(self, request):
        if request["method"] != "tools/list":
            if request["params"].get("name") == "summary":
                assert request["params"]["arguments"] == {"query": "闸门"}
                self.business.append(request["id"])
                self.reply(request["id"], result={"content": [], "structuredContent": {"document": "DOC-001"}})
                return
            return super().dispatch(request)
        params = request["params"]
        cursor = params.get("cursor")
        self.seen.append((request["id"], cursor))
        assert "arguments" not in params and "name" not in params
        assert params["_meta"]["io.modelcontextprotocol/clientInfo"]
        if cursor == "" and self.variant == "unavailable":
            self.reply(request["id"], status=503, error={"code": -32000, "message": "Second catalog page unavailable"})
            return
        names, next_cursor, ttl = {
            None: (["search"], "", 5000), "": (["summary"], "opaque\x00β", 3000),
            "opaque\x00β": ([], None, 1500),
        }[cursor]
        if self.variant == "single":
            assert cursor is None
            names, next_cursor, ttl = ["search", "summary"], None, 1500
        if cursor == "" and self.variant == "repeat":
            next_cursor = ""
        if cursor == "" and self.variant == "duplicate":
            names = ["search"]
        if cursor == "opaque\x00β" and self.variant == "limit":
            next_cursor = "fourth-page"
        result = {"tools": [{"name": name, "description": f"Registered {name}",
                            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                                            "required": ["query"], "additionalProperties": False}} for name in names],
                  "ttlMs": ttl, "cacheScope": "public"}
        if next_cursor is not None:
            result["nextCursor"] = next_cursor
        self.reply(request["id"], result=result)


def listing(port, identity="clients-catalog", token=None, **params):
    auth = {"Authorization": "Bearer " + token} if token else None
    return exchange(port, message("tools/list", identity, **params), auth)


def names(reply):
    return {item["name"] for item in reply["result"]["tools"]}


def run(binary, root, documents, operations):
    route, database, policy = (root / name for name in ("routing.json", "pins.sqlite", "policy.json"))
    reader = entry("reader", documents, "search", catalog_cache_ms=2000)
    reader.pop("tool")
    reader["tools"] = ["search", "summary"]
    publish(route, reader, entry("ops", operations, "add"))
    common = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_CATALOG_PAGES": "3"}
    Paged.variant = "valid"
    Paged.seen.clear()
    with gateway_process(binary, env=common) as gateway:
        code, details = listing(gateway, "mcpguard-page-2")
        assert code == 200 and names(details) == {"reader__search", "reader__summary", "ops__add"}, details
        assert details["result"]["ttlMs"] <= 500 and "nextCursor" not in details["result"]
        assert [cursor for _, cursor in Paged.seen] == [None, "", "opaque\x00β"], Paged.seen
        assert len({identity for identity, _ in Paged.seen}) == 3, Paged.seen
        status, cached = listing(gateway, "cached")
        assert status == 200 and names(cached) == names(details) and len(Paged.seen) == 3
        status, error = listing(gateway, "unexpected-client-cursor", cursor="")
        assert status == 400 and error["error"]["code"] == -32602 and len(Paged.seen) == 3

    for variant, visits in (("repeat", 2), ("duplicate", 2), ("limit", 3), ("unavailable", 2)):
        Paged.variant = variant
        Paged.seen.clear()
        with gateway_process(binary, env=common) as gateway:
            status, partial = listing(gateway)
            assert status == 200 and names(partial) == {"ops__add"}, (variant, partial)
            assert len(Paged.seen) == visits, (variant, Paged.seen)
            assert partial["result"]["cacheScope"] == "private" and partial["result"]["ttlMs"] == 0
            Paged.variant = "valid"
            status, recovered = listing(gateway, "recovered")
            assert status == 200 and "reader__summary" in names(recovered) and len(Paged.seen) == visits + 3

    policy.write_text('{"rules":[]}', encoding="utf-8")
    full = {**common, "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(policy),
            "MCPGUARD_BASELINES": str(database), "MCPGUARD_TOKEN": TOKEN}
    Paged.variant = "valid"
    with gateway_process(binary, env=full) as gateway:
        assert listing(gateway, "unapproved", TOKEN)[0] == 200
        for tool in ("reader__search", "reader__summary"):
            approval(binary, database, tool, pins(database, "@registry/" + tool, 0)[1])
        def call(identity):
            return exchange(gateway, message("tools/call", identity, name="reader__summary", arguments={"query": "闸门"}),
                            {"Authorization": "Bearer " + TOKEN})
        Paged.seen.clear()
        Paged.business.clear()
        code, reply = call("checked")
        assert code == 200 and reply["result"] and len(Paged.seen) == 3 and Paged.business == ["checked"], reply
        Paged.variant = "repeat"
        assert call("blocked-catalog")[0] == 502
        assert Paged.business == ["checked"]
        seen = list(Paged.seen)
        for continuation in ({"requestState": "local-synthetic-state"}, {"inputResponses": {}}):
            status, response = exchange(gateway, message("tools/call", "unsupported", name="reader__summary",
                arguments={"query": "闸门"}, **continuation), {"Authorization": "Bearer " + TOKEN})
            assert status == 400 and response["error"]["code"] == -32602
            assert Paged.seen == seen and Paged.business == ["checked"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(Paged) as docs, documents_server(OperationsHandler) as ops:
        run(sys.argv[1], Path(temp), docs, ops)
    print("Opaque cursor, bounded aggregation, cache, error isolation and full-call preflight verified")
