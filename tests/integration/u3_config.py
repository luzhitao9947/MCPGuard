"""Startup route configuration stays immutable until a validated restart."""
import argparse
import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m4 import env_for
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from u2_interop import LegacyDocuments


class AlternateDocuments(DocumentsHandler):
    def reply(self, request_id, *, result=None, error=None, status=200):
        if result and "structuredContent" in result:
            hits = result["structuredContent"]["hits"]
            result["structuredContent"] = {"hits": [{**item, "id": "ALT-001"} for item in hits]}
        super().reply(request_id, result=result, error=error, status=status)


def config(version, docs, ops=None, protocol=VERSION):
    upstreams = [{"id": "documents", "port": docs, "protocol": protocol}]
    if ops:
        upstreams.insert(0, {"id": "operations", "port": ops, "protocol": VERSION})
    return {"schema_version": 1, "config_version": version, "upstreams": upstreams}


def query(port, version, expected, *, sse=False):
    request = message("tools/call", "config-case", name="documents__search", arguments={"query": "闸门"})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/mcp", json.dumps(request), {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "documents__search",
        })
        response = conn.getresponse()
        assert response.status == 200 and response.getheader("Mcpguard-Config-Version") == version
        raw = response.read()
        if sse:
            raw = next(line[6:] for line in raw.splitlines() if line.startswith(b"data: "))
        payload = json.loads(raw)
        assert payload["id"] == "config-case" and payload["result"]["structuredContent"]["hits"][0]["id"] == expected
    finally:
        conn.close()


def rejected(binary, env, *args):
    child = subprocess.run([binary, *args], env=env, capture_output=True, text=True, timeout=8)
    assert child.returncode != 0 and "MCPGuard listening" not in child.stdout, child


def run(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(DocumentsHandler) as docs, \
            documents_server(AlternateDocuments) as alternate, documents_server(OperationsHandler) as ops, \
            documents_server(LegacyDocuments) as legacy:
        path = Path(temp) / "routes.json"
        trace_log = Path(temp) / "trace.jsonl"
        env = {**env_for("/tmp/unused", "off"), "MCPGUARD_ROUTE_CONFIG": str(path),
               "MCPGUARD_TRACE_LOG": str(trace_log)}

        def write(obj):
            path.write_text(json.dumps(obj), encoding="utf-8")

        write(config("release-1", docs, ops))
        with gateway_process(binary, env=env) as port:
            query(port, "release-1", "DOC-001")
            write(config("release-2", alternate, ops))
            query(port, "release-1", "DOC-001")
        rows = [json.loads(line) for line in trace_log.read_text(encoding="utf-8").splitlines()]
        assert rows and all(r["attributes"]["mcpguard.config.version"] == "release-1" for r in rows)

        with gateway_process(binary, env=env) as port:
            query(port, "release-2", "ALT-001")
        write(config("legacy-outbound", legacy, protocol="2025-11-25"))
        with gateway_process(binary, env=env) as port:
            query(port, "legacy-outbound", "OLD-001", sse=True)

        variants = [
            {**config("bad", docs), "schema_version": 2},
            config("bad version", docs),
            config("collision", docs, docs),
            config("bad-protocol", docs, protocol="unknown"),
            {**config("extra", docs), "unknown": True},
            {**config("duplicate-id", docs), "upstreams": [
                {"id": "documents", "port": p, "protocol": VERSION} for p in (docs, alternate)]},
            {**config("unknown-id", docs), "upstreams": [
                {"id": "unregistered", "port": docs, "protocol": VERSION}]},
        ]
        for candidate in variants:
            write(candidate)
            rejected(binary, env, "0")
        write(config("valid", docs))
        rejected(binary, env, str(docs))
        rejected(binary, env, "0", str(docs))
        rejected(binary, {**env, "MCPGUARD_DOCUMENTS_PROTOCOL": VERSION}, "0")
        path.write_bytes(b" " * 4097)
        rejected(binary, env, "0")
        queue = Path(temp) / "not-a-config.fifo"
        os.mkfifo(queue)
        rejected(binary, {**env, "MCPGUARD_ROUTE_CONFIG": str(queue)}, "0")
    print("Config version bound on startup and traces; disk edits, invalid configs and protocol conflicts checked")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    run(parser.parse_args().binary)
