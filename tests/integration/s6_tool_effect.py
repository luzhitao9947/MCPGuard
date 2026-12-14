"""Verify trusted effect classes and one local synthetic write with a lost reply."""
import argparse
import json
from pathlib import Path
import socket
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from m4 import env_for
from s2_principals import write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, pins, publish


class Peer(DocumentsHandler):
    protocol_version = "HTTP/1.1"
    writes = []
    catalogs = []

    def dispatch(self, request):
        identity, params = request["id"], request["params"]
        if request["method"] == "tools/list":
            self.catalogs.append(self.client_address[1])
            self.reply(identity, result={"tools": [
                {"name": name, "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
                for name in ("read", "append", "unclassified")
            ]})
        elif params["name"] == "append":
            self.writes.append((identity, self.client_address[1]))
            # The isolated fixture applies its synthetic write and loses its response.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_WR)
        else:
            self.reply(identity, result={"content": []})


def verify(binary, root):
    routes, policy, trace = (root / name for name in ("routes.json", "policy.json", "gateway.jsonl"))
    write(policy, {"rules": []})
    with tempfile.TemporaryDirectory(prefix="s6-effect-") as native, documents_server(Peer) as upstream:
        baseline = Path(native) / "pins.sqlite"
        def configure(effect):
            publish(routes, {"id": "fixture", "port": upstream, "protocol": VERSION, "tools": [
                {"name": "read", "effect": "READ_ONLY"}, {"name": "append", "effect": effect}, "unclassified"]})

        configure("NON_IDEMPOTENT_WRITE")
        common = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_TOKEN": TOKEN,
                  "MCPGUARD_TRACE_LOG": str(trace)}
        auth = {"Authorization": "Bearer " + TOKEN}
        with gateway_process(str(binary), env=common) as port:
            status, listed = exchange(port, message("tools/list", "open-catalog"), auth)
            assert status == 200 and {item["name"] for item in listed["result"]["tools"]} == {
                "fixture__read", "fixture__unclassified"}
            status, denied = exchange(port, message("tools/call", "open-write", name="fixture__append", arguments={}), auth)
            assert status == 403 and denied["error"]["data"]["reason"] == "write_requires_full_security"
            assert not Peer.writes
        secure = {**common, "MCPGUARD_SECURITY": "full", "MCPGUARD_POLICY": str(policy),
                  "MCPGUARD_BASELINES": str(baseline)}
        with gateway_process(str(binary), env=secure) as port:
            assert exchange(port, message("tools/list", "enroll"), auth)[0] == 200
            for name in ("fixture__read", "fixture__append", "fixture__unclassified"):
                approval(str(binary), baseline, name, pins(baseline, "@registry/" + name, 0)[1])
            for name in ("read", "unclassified"):
                assert exchange(port, message("tools/call", name, name="fixture__" + name, arguments={}), auth)[0] == 200
            status, result = exchange(port, message("tools/call", "reply-lost", name="fixture__append", arguments={}), auth)
            assert status == 502 and result["id"] == "reply-lost"
            assert len(Peer.writes) == 1 and Peer.writes[0][0] == "reply-lost"
            assert Peer.writes[0][1] not in Peer.catalogs
        initial_fingerprint = pins(baseline, "@registry/fixture__append", 0)[0]
        configure("IDEMPOTENT_WRITE")
        with gateway_process(str(binary), env=secure) as port:
            status, result = exchange(port, message("tools/call", "reclassified", name="fixture__append", arguments={}), auth)
            assert status == 403 and result["error"]["data"]["reason"] == "definition_quarantined"
        approved, pending = pins(baseline, "@registry/fixture__append", 0)
        assert approved == initial_fingerprint and pending != approved
        assert len(Peer.writes) == 1
    terminal = [row["attributes"] for line in trace.read_text(encoding="utf-8").splitlines()
                if (row := json.loads(line))["event"] == "mcp.gateway.receive"]
    assert any(row.get("mcpguard.tool.effect") == "UNKNOWN_EFFECT" and row.get("mcp.tool.name") == "fixture__unclassified"
               for row in terminal)
    write_audit = [row for row in terminal if row.get("mcpguard.tool.effect") == "NON_IDEMPOTENT_WRITE" and
                   row.get("mcp.tool.name") == "fixture__append"]
    assert len(write_audit) == 1 and write_audit[0]["mcp.tool.outcome"] == "unknown"
    report = {"gateway_sha256": digest(binary), "actual_synthetic_writes": 1, "lost_response_http": 502,
              "outcome": "unknown", "new_connection_used": True, "reclassification_requires_approval": True,
              "unverified_read_hint_ignored": True, "unprotected_write_rejected": True}
    write(root / "report.json", report)
    write(root / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {p.name: digest(p) for p in root.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s6-effect-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output)
