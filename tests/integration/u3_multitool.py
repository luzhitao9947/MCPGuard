"""Verify distinct tools that share a single bounded upstream."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from u1_capacity import metrics
from u3_config import rejected
from u3_registry import TOKEN, entry, pins, publish


class MultiDocuments(DocumentsHandler):
    state = "normal"
    business = []
    listed = 0
    entered = threading.Event()
    release = threading.Event()

    def do_POST(self):
        rpc = self.read_mcp_request()
        if not rpc:
            return
        fixture = type(self)
        if rpc["method"] == "tools/list":
            fixture.listed += 1
            tools = [
                {"name": name, "description": f"Read-only {name} fixture",
                 "inputSchema": {"type": "object", "properties": {key: {"type": "string"}},
                                 "required": [key], "additionalProperties": False}}
                for name, key in (("search", "query"), ("summary", "document"))
            ]
            if self.state == "reverse":
                tools.reverse()
            elif self.state == "changed":
                tools[1]["description"] = "Revised read-only summary fixture"
            elif self.state == "removed":
                tools = tools[:1]
            elif self.state == "duplicate":
                tools[1] = tools[0]
            elif self.state == "unregistered":
                tools[1]["name"] = "unexpected"
            self.reply(rpc["id"], result={"tools": tools, "cacheScope": "public", "ttlMs": 3000})
            return

        assert rpc["method"] == "tools/call"
        name = rpc["params"]["name"]
        assert self.headers["Mcp-Name"] == name and name in {"search", "summary"}
        args = rpc["params"]["arguments"]
        key = "query" if name == "search" else "document"
        assert list(args) == [key], args
        fixture.business.append(name)
        if args[key] == "held":
            self.entered.set()
            self.release.wait(2)
        self.reply(rpc["id"], result={"content": [],
                                     "structuredContent": {"tool": name, "value": args[key]}})


def reset():
    MultiDocuments.state = "normal"
    MultiDocuments.business = []
    MultiDocuments.listed = 0
    MultiDocuments.entered.clear()
    MultiDocuments.release.clear()


def multi_entry(port, **settings):
    config = entry("reader", port, **settings)
    del config["tool"]
    config["tools"] = ["search", "summary"]
    return config


def invoke(port, short, *, token=None, value="DOC-001"):
    key = "query" if short == "search" else "document"
    rpc = message("tools/call", "test-" + short, name="reader__" + short, arguments={key: value})
    return exchange(port, rpc, token)


def listing(port, request_id, headers=None):
    status, response = exchange(port, message("tools/list", request_id), headers)
    assert status == 200 and response["id"] == request_id
    return [tool["name"] for tool in response["result"]["tools"]]


def approval(binary, database, name, digest, expected=True):
    result = subprocess.run([binary, "--approve-route", str(database), name, digest],
                            capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) == expected, result.stderr


def cache_and_capacity(binary, path, env, docs, ops):
    reset()
    publish(path, multi_entry(docs, max_active=1, catalog_cache_ms=1000),
            entry("operations", ops, "add"))
    with gateway_process(binary, env=env) as port, ThreadPoolExecutor(2) as pool:
        names = ["reader__search", "reader__summary", "operations__add"]
        assert listing(port, "first") == listing(port, "second") == names
        assert MultiDocuments.listed == 1 and metrics(port)["mcpguard_catalog_cache_hits_total"] == 1

        for method in ("search", "summary"):
            code, body = invoke(port, method)
            assert code == 200 and body["result"]["structuredContent"]["tool"] == method

        held = pool.submit(invoke, port, "search", value="held")
        try:
            assert MultiDocuments.entered.wait(1.2)
            assert invoke(port, "summary")[0] == 503
            added = message("tools/call", "separate", name="operations__add", arguments={"left": 7, "right": 8})
            assert exchange(port, added)[1]["result"]["structuredContent"]["total"] == 15
            assert metrics(port)['mcpguard_response_reason_total{reason="gateway_upstream_limit"}'] == 1
        finally:
            MultiDocuments.release.set()
        assert held.result()[0] == 200


def independent_rate_limit(binary, path, env, docs):
    reset()
    publish(path, multi_entry(docs))
    policy = path.with_name("multitool-rate.json")
    policy.write_text('{"callsPerSecond":1,"rules":[]}', encoding="utf-8")
    guarded = {**env, "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_TOKEN": TOKEN}
    auth = {"Authorization": "Bearer " + TOKEN}
    with gateway_process(binary, env=guarded) as port:
        for _ in range(3):
            # Both Python and the gateway observe CLOCK_MONOTONIC seconds in WSL.
            now = time.monotonic()
            time.sleep(1.01 - now % 1)
            epoch = int(time.monotonic())
            statuses = [invoke(port, name, token=auth)[0]
                        for name in ("search", "search", "summary", "summary")]
            if int(time.monotonic()) == epoch:
                assert statuses == [200, 429, 200, 429], statuses
                return
        raise AssertionError("Unable to measure rate limits within one clock interval")


def approvals(binary, path, env, docs):
    reset()
    database = path.with_name("multitool.sqlite3")
    policy = path.with_name("multitool-policy.json")
    policy.write_text('{"rules":[]}', encoding="utf-8")
    guarded = {**env, "MCPGUARD_SECURITY": "full", "MCPGUARD_BASELINES": str(database),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_TOKEN": TOKEN}
    auth = {"Authorization": "Bearer " + TOKEN}
    publish(path, multi_entry(docs))
    search = "@registry/reader__search"
    summary = "@registry/reader__summary"
    with gateway_process(binary, env=guarded) as port:
        assert listing(port, 1, auth) == []
        first = pins(database, search, 0)[1]
        second = pins(database, summary, 0)[1]
        assert first and second and first != second
        approval(binary, database, "reader__summary", first, False)
        approval(binary, database, "reader__search", first)
        assert listing(port, 2, auth) == ["reader__search"]
        assert invoke(port, "summary", token=auth)[0] == 403 and not MultiDocuments.business
        assert invoke(port, "search", token=auth)[0] == 200
        approval(binary, database, "reader__summary", second)

        MultiDocuments.state = "reverse"
        assert listing(port, 3, auth) == ["reader__search", "reader__summary"]
        assert invoke(port, "summary", token=auth)[0] == 200

        MultiDocuments.state = "changed"
        assert listing(port, 4, auth) == ["reader__search"]
        assert pins(database, search, 0) == (first, None)
        previous, pending = pins(database, summary, 0)
        assert previous == second and pending and pending != second
        assert invoke(port, "summary", token=auth)[0] == 403
        assert invoke(port, "search", token=auth)[0] == 200
        approval(binary, database, "reader__summary", pending)

        MultiDocuments.state = "removed"
        assert listing(port, 5, auth) == ["reader__search"]
        assert pins(database, summary, 0) == (pending, "removed")
        assert invoke(port, "summary", token=auth)[0] == 403
        for malformed in ("duplicate", "unregistered"):
            MultiDocuments.state = malformed
            before = list(MultiDocuments.business)
            assert exchange(port, message("tools/list", "bad"), auth)[0] == 502
            assert invoke(port, "search", token=auth)[0] == 502
            assert MultiDocuments.business == before
            assert pins(database, search, 0) == (first, None)
        MultiDocuments.state = "normal"
        assert invoke(port, "search", token=auth)[0] == 200


def run(binary):
    with tempfile.TemporaryDirectory() as temp, documents_server(MultiDocuments) as docs, \
            documents_server(OperationsHandler) as ops:
        path = Path(temp) / "registry.json"
        env = {**env_for("/tmp/unused", "off"), "MCPGUARD_ROUTE_CONFIG": str(path), "MCPGUARD_METRICS": "on"}
        cache_and_capacity(binary, path, env, docs, ops)
        independent_rate_limit(binary, path, env, docs)
        approvals(binary, path, env, docs)
        for bad in ({**multi_entry(docs), "tool": "search"},
                    {**multi_entry(docs), "tools": ["search", "search"]},
                    {**multi_entry(docs), "tools": ["search", None]},
                    {**multi_entry(docs), "tools": []},
                    {**multi_entry(docs), "tools": [f"tool_{i}" for i in range(9)]}):
            publish(path, bad)
            rejected(binary, env, "0")
    print("Shared upstream, tool-specific approval, independent drift, catalog validation and cache passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    run(parser.parse_args().binary)
