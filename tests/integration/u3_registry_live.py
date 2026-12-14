"""Validate admission and full approvals through versioned tool mappings."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m4 import env_for
from u3_multitool import approval, multi_entry
from u3_policy_snapshot import change
from u3_registry import TOKEN, pins
from u3_snapshot import HeldCatalog, reset_catalog, state


def write(path, upstream, version, catalog, tools, **binding):
    candidate = path.with_suffix(".tmp")
    candidate.write_text(json.dumps({"schema_version": 2, "config_version": version,
                                    "catalog_version": catalog, "upstreams": [
                                        multi_entry(upstream, max_active=4, **binding) | {"tools": tools}
                                    ]}), encoding="utf-8")
    candidate.replace(path)


def exchange(port, method, name="search", value="normal"):
    rpc = message(method, value)
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "Mcp-Method": method,
               "MCP-Protocol-Version": VERSION, "Connection": "close"}
    if method == "tools/call":
        headers["Mcp-Name"] = "reader__" + name
        field = "query" if name == "search" else "document"
        rpc["params"].update(name=headers["Mcp-Name"], arguments={field: value})
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        conn.request("POST", "/mcp", json.dumps(rpc), headers)
        reply = conn.getresponse()
        body = json.loads(reply.read())
        assert body["id"] == value
        return reply.status, reply.getheader("Mcpguard-Catalog-Version"), body


def names(reply):
    return [tool["name"] for tool in reply[2]["result"]["tools"]]


def scenario(binary, root, upstream):
    reset_catalog()
    HeldCatalog.state = "removed"
    initial, candidate, database, approvals, policy = (
        root / name for name in ("initial.json", "next.json", "routes.db", "pins.db", "policy.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    write(initial, upstream, "A", "C1", ["search"])
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(initial),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_BASELINES": str(approvals), "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_METRICS": "on"}
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert names(exchange(port, "tools/list")) == []
        first = pins(approvals, "@registry/reader__search", 0)[1]
        approval(binary, approvals, "reader__search", first)
        write(candidate, upstream, "B", "C2", ["summary", "search"])
        with closing(sqlite3.connect(database, timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            change(port, pid, signal.SIGHUP, "rejected")
            assert state(database) == ("A", None)
            lock.rollback()
        with ThreadPoolExecutor(2) as pool:
            call = pool.submit(exchange, port, "tools/call", "search", "held")
            try:
                assert HeldCatalog.entered.wait(1.2)
                HeldCatalog.hold_listing.set()
                listing = pool.submit(exchange, port, "tools/list")
                assert HeldCatalog.listing_entered.wait(1.2)
                change(port, pid, signal.SIGHUP, "published")
                HeldCatalog.state = "normal"
                assert state(database) == ("B", "A")
                result = exchange(port, "tools/call", "summary")
                assert result[:2] == (403, "C2")
                assert result[2]["error"]["data"]["reason"] == "definition_quarantined"
            finally:
                HeldCatalog.release.set()
                HeldCatalog.finish_listing.set()
            assert call.result()[:2] == (200, "C1")
            old = listing.result()
            assert old[:2] == (200, "C1") and names(old) == ["reader__search"]
        pending = pins(approvals, "@registry/reader__summary", 0)[1]
        approval(binary, approvals, "reader__summary", first, False)
        approval(binary, approvals, "reader__summary", pending)
        new = exchange(port, "tools/list")
        assert new[:2] == (200, "C2") and names(new) == ["reader__summary", "reader__search"]
        for catalog, tools, binding in (("C2", ["search"], {}), ("C1", ["summary"], {}),
                                        ("C3", ["search", "search"], {}), ("C3", ["search"], {"id": "other"})):
            write(candidate, upstream, "invalid", catalog, tools, **binding)
            change(port, pid, signal.SIGHUP, "rejected")
            assert state(database) == ("B", "A")
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert exchange(port, "tools/call", "summary")[:2] == (200, "C2")
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A", None)
        assert exchange(port, "tools/call", "summary")[:2] == (400, "C1")
        assert exchange(port, "tools/list")[0] == 502  # Upstream still advertises an unregistered tool.
        HeldCatalog.state = "removed"
        assert exchange(port, "tools/call")[:2] == (200, "C1")
    assert pins(approvals, "@registry/reader__summary", 0) == (pending, None)

    HeldCatalog.state = "normal"
    write(initial, upstream, "rate-a", "order-a", ["search", "summary"])
    policy.write_text('{"rules":[],"callsPerSecond":1}', encoding="utf-8")
    env.update(MCPGUARD_SECURITY="pattern", MCPGUARD_ROUTE_STATE=str(root / "rate.db"))
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        for attempt in range(4):
            time.sleep(1.02 - (time.monotonic() % 1))
            second = int(time.monotonic())
            assert exchange(port, "tools/call", "search")[0] == 200
            reverse = attempt % 2 == 0
            tools = ["summary", "search"] if reverse else ["search", "summary"]
            write(candidate, upstream, f"rate-{attempt}", "order-b" if reverse else "order-a", tools)
            change(port, pid, signal.SIGHUP, "published")
            status = exchange(port, "tools/call", "search")[0]
            if int(time.monotonic()) == second:
                assert status == 429
                assert exchange(port, "tools/call", "summary")[0] == 200
                break
        else:
            raise AssertionError("Could not complete reload within one rate window")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Versioned registry, bound in-flight calls, approval, rollback, and rate identity passed")
