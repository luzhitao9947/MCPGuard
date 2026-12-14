"""Test durable rule versions with real HTTP, SQLite, and a held upstream call."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m4 import env_for
from u3_approval_worker import metric
from u3_config import rejected
from u3_multitool import approval, multi_entry
from u3_registry import TOKEN, pins
from u3_snapshot import HeldCatalog, reset_catalog, state, wait_for


def write(path, upstream, version, policy_version, policy):
    candidate = path.with_suffix(".tmp")
    candidate.write_text(json.dumps({"schema_version": 2, "config_version": version,
                                    "upstreams": [multi_entry(upstream, max_active=4)],
                                    "policy_version": policy_version, "policy": policy}), encoding="utf-8")
    candidate.replace(path)


def exchange(port, method, call_id="test", trace_id=None):
    payload = message(method, call_id)
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "Mcp-Method": method,
               "MCP-Protocol-Version": VERSION, "Connection": "close"}
    if method == "tools/call":
        headers["Mcp-Name"] = "reader__search"
        payload["params"].update(name="reader__search", arguments={"query": call_id})
    if trace_id:
        headers["traceparent"] = f"00-{trace_id}-1234567890abcdef-01"
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("POST", "/mcp", json.dumps(payload), headers)
        reply = connection.getresponse()
        body = json.loads(reply.read())
        assert body.get("id") == call_id
        return (reply.status, reply.getheader("Mcpguard-Config-Version"),
                reply.getheader("Mcpguard-Policy-Version"), body)


def change(port, pid, action, outcome):
    key = f'mcpguard_route_snapshot_total{{outcome="{outcome}"}}'
    before = metric(port, key)
    os.kill(pid, action)
    wait_for(lambda: metric(port, key) == before + 1)


def run(binary, root, upstream):
    reset_catalog()
    startup, candidate, database, approvals, trace = (
        root / name for name in ("startup.json", "next.json", "routes.sqlite", "pins.sqlite", "trace.jsonl"))
    baseline = {"callsPerSecond": 30, "rules": []}
    updated = {**baseline, "rules": [
        {"id": "filter_output", "scope": "output", "action": "DENY", "pattern": "structuredContent|value"},
        {"id": "filter_arguments", "scope": "arguments", "action": "DENY", "pattern": "deny-intent"},
        {"id": "filter_catalog", "scope": "catalog", "action": "QUARANTINE", "pattern": "Read-only summary"},
    ]}
    write(startup, upstream, "A", "P1", baseline)
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(startup),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_BASELINES": str(approvals), "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_METRICS": "on", "MCPGUARD_TRACE_LOG": str(trace)}
    rejected(binary, {**env, "MCPGUARD_POLICY": str(startup)}, "0")
    old_trace, new_trace = "1" * 32, "2" * 32
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert exchange(port, "tools/list")[3]["result"]["tools"] == []
        for tool in ("reader__search", "reader__summary"):
            pending = pins(approvals, "@registry/" + tool, 0)[1]
            approval(binary, approvals, tool, pending)
        write(candidate, upstream, "B", "P2", updated)
        with closing(sqlite3.connect(database, timeout=0)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT active FROM route_snapshot_v1").fetchone()
            change(port, pid, signal.SIGHUP, "rejected")
            assert state(database) == ("A", None)
            assert exchange(port, "tools/call", "busy")[:3] == (200, "A", "P1")
            reader.rollback()
        with ThreadPoolExecutor(2) as pool:
            old = pool.submit(exchange, port, "tools/call", "held", old_trace)
            try:
                assert HeldCatalog.entered.wait(1.2)
                HeldCatalog.hold_listing.set()
                old_catalog = pool.submit(exchange, port, "tools/list", "old-catalog")
                assert HeldCatalog.listing_entered.wait(1.2)
                change(port, pid, signal.SIGHUP, "published")
                assert not old.done()
                assert state(database) == ("B", "A")
                status, config, policy, body = exchange(port, "tools/call", "fresh", new_trace)
                assert (status, config, policy) == (403, "B", "P2")
                assert body["error"]["data"]["reason"] == "filter_output", body
            finally:
                HeldCatalog.release.set()
                HeldCatalog.finish_listing.set()
            assert old.result()[:3] == (200, "A", "P1")
            listing = old_catalog.result()
            assert listing[:3] == (200, "A", "P1")
            assert [tool["name"] for tool in listing[3]["result"]["tools"]] == ["reader__search", "reader__summary"]
        assert exchange(port, "tools/call", "deny-intent")[3]["error"]["data"]["reason"] == "filter_arguments"
        assert [tool["name"] for tool in exchange(port, "tools/list")[3]["result"]["tools"]] == ["reader__search"]
        invalid = [("P2", baseline), ("P1", updated), ("P3", {**baseline, "callsPerSecond": 31}),
                   ("P3", {**baseline, "typo": []}),
                   ("P3", {**baseline, "rules": [{**updated["rules"][0], "pattern": "("}]})]
        for policy_version, policy in invalid:
            write(candidate, upstream, "invalid", policy_version, policy)
            change(port, pid, signal.SIGHUP, "rejected")
            assert state(database) == ("B", "A")

    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    for trace_id, version in ((old_trace, "P1"), (new_trace, "P2")):
        spans = [row for row in rows if row["trace_id"] == trace_id]
        assert {"mcp.gateway.receive", "mcp.upstream.request"} <= {row["event"] for row in spans}
        assert all(span["attributes"]["mcpguard.policy.version"] == version for span in spans)

    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert exchange(port, "tools/call")[:3] == (403, "B", "P2")
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A", None)
        assert exchange(port, "tools/call")[:3] == (200, "A", "P1")
        write(candidate, upstream, "C", "P1", baseline)
        change(port, pid, signal.SIGHUP, "published")
        assert state(database) == ("C", "A")
        assert exchange(port, "tools/call")[:3] == (200, "C", "P1")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as port:
        run(sys.argv[1], Path(temp), port)
    print("Policy binding, compile and commit failures, restart and rollback passed")
