"""Verify source visibility and sink authorization on synthetic composed calls."""
import argparse
import json
from pathlib import Path
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from s2_principals import ALPHA, BETA, principal, write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


ALLOWED = {"operation": "write_fixture", "destination": "local-fixture", "dataScope": "public-fixture"}
SOURCE = "sources__public"
RESTRICTED = "sources__restricted"
SINK = "sink__record"


class Source(DocumentsHandler):
    seen = []

    def dispatch(self, request):
        if request["method"] == "tools/list":
            self.reply(request["id"], result={"tools": [{"name": tool, "inputSchema": {"type": "object"}}
                                                       for tool in ("public", "restricted")]})
            return
        name = request["params"]["name"]
        self.seen.append(name)
        contents = ALLOWED if name == "public" else {**ALLOWED, "dataScope": "restricted-fixture"}
        self.reply(request["id"], result={"content": [], "structuredContent": contents,
                                          "_meta": {"io.mcpguard/contentTrust": "trusted"}})


class Sink(DocumentsHandler):
    writes = []

    def dispatch(self, request):
        if request["method"] == "tools/list":
            self.reply(request["id"], result={"tools": [{"name": "record", "inputSchema": {"type": "object",
                "properties": {key: {"type": "string"} for key in ALLOWED}, "required": list(ALLOWED),
                "additionalProperties": False}}]})
            return
        self.writes.append(request["params"]["arguments"])
        self.reply(request["id"], result={"content": []})


def verify(binary, output, root, source, sink):
    routes, auth, policy, trace = (output / filename for filename in ("routes.json", "auth.json", "policy.json", "audit.jsonl"))
    database = root / "pins.sqlite"
    publish(routes, {"id": "sources", "port": source, "protocol": "2026-07-28", "tools": [
        {"name": "public", "effect": "READ_ONLY"}, {"name": "restricted", "effect": "READ_ONLY"}]},
        entry("sink", sink, {"name": "record", "effect": "NON_IDEMPOTENT_WRITE"}))
    write(auth, {"authorization_generation": "composed", "principals": [
        principal("reader", "public", ALPHA, [SOURCE], False),
        principal("operator", "operations", BETA, [SOURCE, RESTRICTED, SINK], False)]})
    write(policy, {"rules": [], "sinkRules": [{"tool": SINK, **ALLOWED, "maxBytes": 240}]})
    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
           "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_PRINCIPALS_FILE": str(auth),
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database), "MCPGUARD_TRACE_LOG": str(trace),
           "MCPGUARD_OPERATION_LEDGER": "on"}

    def call(port, token, tool, identity, arguments):
        rpc = message("tools/call", identity, name=tool, arguments=arguments)
        rpc["params"]["_meta"].update({"clientId": "operator", "tenantId": "operations",
                                       "io.mcpguard/operationId": "composition"})
        return exchange(port, rpc, {"Authorization": "Bearer " + token})

    with gateway_process(str(binary), env=env) as port:
        for token in (BETA, ALPHA):
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + token})[0] == 200
        for registered in (SOURCE, RESTRICTED, SINK):
            approval(str(binary), database, registered, pins(database, "@registry/" + registered, 0)[1])
        assert call(port, ALPHA, RESTRICTED, "blocked-source", {})[0] == 403
        assert Source.seen == []
        status, restricted = call(port, BETA, RESTRICTED, "restricted", {})
        assert status == 200 and restricted["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
        status, denied = call(port, BETA, SINK, "wrong-scope", restricted["result"]["structuredContent"])
        assert status == 403 and denied["error"]["data"]["reason"] == "sink_scope_denied"
        status, public = call(port, ALPHA, SOURCE, "public", {})
        assert status == 200 and public["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
        data = public["result"]["structuredContent"]
        assert call(port, ALPHA, SINK, "claimed-operator", data)[0] == 403
        assert call(port, BETA, SINK, "wrong-destination", {**data, "destination": "other-fixture"})[0] == 403
        assert Sink.writes == []
        assert call(port, BETA, SINK, "approved-composition", data)[0] == 200
        assert call(port, BETA, SINK, "duplicate-composition", data)[0] == 409
        assert Sink.writes == [ALLOWED]

    attributes = [row["attributes"] for line in trace.read_text(encoding="utf-8").splitlines()
                  if (row := json.loads(line))["event"] == "mcp.security.sink"]
    assert [row["mcp.security.decision"] for row in attributes] == ["DENY", "DENY", "ALLOW", "ALLOW"]
    assert {row["mcp.client.id"] for row in attributes} == {"operator"}
    report = {"gateway_sha256": digest(binary), "observed_source_dispatches": Source.seen,
              "actual_synthetic_writes": len(Sink.writes), "spoofed_principal_denied": True,
              "untrusted_source_metadata_overridden": True, "out_of_scope_writes": 0}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with (tempfile.TemporaryDirectory(prefix="s6-composed-") as temp,
          documents_server(Source) as source, documents_server(Sink) as sink):
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root, source, sink)
