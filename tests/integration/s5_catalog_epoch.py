"""Verify an in-progress paginated catalog stays on its original route snapshot."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import signal
import tempfile
from threading import Event

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m4 import env_for
from s2_principals import write
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry


def tool(name):
    return {"name": name, "inputSchema": {"type": "object"}}


class Pagination(DocumentsHandler):
    second_page, release = Event(), Event()

    def dispatch(self, request):
        assert request["method"] == "tools/list"
        identity = request["id"]
        if request["params"].get("cursor") == "remaining":
            self.second_page.set()
            assert self.release.wait(5)
            result = {"tools": [tool("old")]}
        elif identity == "old-list":
            result = {"tools": [tool("first")], "nextCursor": "remaining"}
        else:
            result = {"tools": [tool("first"), tool("new")]}
        self.reply(identity, result=result)


def verify(binary, output):
    startup, candidate = output / "startup.json", output / "candidate.json"
    with (tempfile.TemporaryDirectory(prefix="s5-catalog-state-") as tmp, documents_server(Pagination) as peer):
        def config(name, version, final_tool):
            upstream = entry("catalog", peer)
            upstream.pop("tool")
            upstream["tools"] = ["first", final_tool]
            return {"schema_version": 2, "config_version": name, "catalog_version": version, "upstreams": [upstream]}

        write(startup, config("catalog-A", "tools-A", "old"))
        write(candidate, config("catalog-B", "tools-B", "new"))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(startup), "MCPGUARD_ROUTE_RELOAD": str(candidate),
               "MCPGUARD_ROUTE_STATE": str(Path(tmp) / "routes.sqlite"), "MCPGUARD_CATALOG_PAGES": "2",
               "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN}
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            def listing(identity):
                headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                           "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION,
                           "Mcp-Method": "tools/list"}
                with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
                    conn.request("POST", "/mcp", json.dumps(message("tools/list", identity)), headers)
                    response = conn.getresponse()
                    document = json.loads(response.read())
                    assert response.status == 200 and document["id"] == identity
                    return {"config": response.getheader("Mcpguard-Config-Version"),
                            "catalog": response.getheader("Mcpguard-Catalog-Version"),
                            "tools": sorted(item["name"] for item in document["result"]["tools"])}

            with ThreadPoolExecutor(1) as pool:
                held = pool.submit(listing, "old-list")
                try:
                    assert Pagination.second_page.wait(3)
                    change(port, pid, signal.SIGHUP, "published")
                    assert not held.done()
                    after = listing("new-list")
                finally:
                    Pagination.release.set()
                before = held.result(timeout=3)
    assert before == {"config": "catalog-A", "catalog": "tools-A", "tools": ["catalog__first", "catalog__old"]}
    assert after == {"config": "catalog-B", "catalog": "tools-B", "tools": ["catalog__first", "catalog__new"]}
    report = {"gateway_sha256": digest(binary), "held_request": before, "new_request": after,
              "publication_during_second_page": True}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s5-catalog-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output)
