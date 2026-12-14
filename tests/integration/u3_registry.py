"""Exercise bounded registry routes, per-upstream admission and scoped approvals."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from m4 import env_for
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from u1_capacity import HeldDocuments, hold, metrics
from u3_config import AlternateDocuments, rejected

TOKEN = "mcpguard-registry-local-fixture-token"


def entry(identity, port, tool="search", **settings):
    return {"id": identity, "port": port, "protocol": VERSION, "tool": tool, **settings}


def publish(path, *entries):
    path.write_text(json.dumps({"schema_version": 2, "config_version": "registry-1",
                               "upstreams": entries}), encoding="utf-8")


def call(port, name, *, query="闸门", headers=None):
    args = {"left": 2, "right": 3} if name.endswith("__add") else {"query": query}
    return exchange(port, message("tools/call", "route-case", name=name, arguments=args), headers)


def available(binary, path, env):
    with documents_server(DocumentsHandler) as docs, documents_server(AlternateDocuments) as logs, \
            documents_server(OperationsHandler) as ops, socket.socket() as absent:
        absent.bind(("127.0.0.1", 0))
        publish(path, entry("documents", docs), entry("logs", logs), entry("operations", ops, "add"),
                entry("offline", absent.getsockname()[1]))
        with gateway_process(binary, env=env) as port:
            status, reply = exchange(port, message("tools/list", "registry-list"))
            assert status == 200 and sorted(tool["name"] for tool in reply["result"]["tools"]) == [
                "documents__search", "logs__search", "operations__add"]
            assert reply["result"]["ttlMs"] == 0
            for name, identity in (("documents__search", "DOC-001"), ("logs__search", "ALT-001")):
                status, reply = call(port, name)
                assert status == 200 and reply["result"]["structuredContent"]["hits"][0]["id"] == identity
            assert call(port, "operations__add")[1]["result"]["structuredContent"]["total"] == 5
            assert call(port, "unregistered__search")[0] == 400
            assert call(port, "offline__search")[0] == 502
            snapshot = metrics(port)
            assert snapshot['mcpguard_upstream_last_status{server="logs"}'] == 200
            assert snapshot['mcpguard_upstream_last_status{server="offline"}'] == 502

        # The operator supplies a fixed loopback port and a unique registry identity.
        for entries in ([entry("logs", docs), entry("logs", logs)],
                        [entry("one", docs), entry("two", docs)],
                        [entry("remote", docs, url="https://example.invalid")],
                        [entry("bad__namespace", docs)], [entry("bad-tool", docs, "has space")],
                        [entry("capacity", docs, max_active=99)],
                        [entry("bad-cache", docs, catalog_cache_ms=60001)],
                        [entry(f"extra-{i}", 1000 + i) for i in range(9)]):
            publish(path, *entries)
            rejected(binary, env, "0")
        publish(path, entry("valid", docs))
        rejected(binary, {**env, "MCPGUARD_DOCUMENTS_ACTIVE": "1"}, "0")


class CountedCatalog(DocumentsHandler):
    listed = 0
    cache_scope = "private"

    def reply(self, request_id, *, result=None, error=None, status=200):
        if result and "tools" in result:
            type(self).listed += 1
            result["ttlMs"] = 1000
            result["cacheScope"] = self.cache_scope
        super().reply(request_id, result=result, error=error, status=status)


class PublicCatalog(CountedCatalog):
    cache_scope = "public"


def cache_catalog(binary, path, env):
    cases = ((PublicCatalog, True, "off"), (CountedCatalog, False, "off"),
             (PublicCatalog, False, "pattern"), (PublicCatalog, False, "full"))
    for fixture, cached, mode in cases:
        fixture.listed = 0
        gateway_env = {**env, "MCPGUARD_SECURITY": mode}
        headers = None
        if mode != "off":
            policy = path.with_name("cache_policy.json")
            policy.write_text('{"rules":[]}', encoding="utf-8")
            gateway_env.update(MCPGUARD_TOKEN=TOKEN, MCPGUARD_POLICY=str(policy),
                               MCPGUARD_BASELINES=str(path.with_name("cache_pins.sqlite3")))
            headers = {"Authorization": "Bearer " + TOKEN}
        with documents_server(fixture) as docs:
            publish(path, entry("documents", docs, catalog_cache_ms=350))
            with gateway_process(binary, env=gateway_env) as port:
                for request_id in ("first", "second"):
                    status, response = exchange(port, message("tools/list", request_id), headers)
                    assert status == 200 and response["id"] == request_id
                assert fixture.listed == (1 if cached else 2)
                if cached:
                    assert response["result"]["cacheScope"] == "public"
                    assert 0 <= response["result"]["ttlMs"] <= 350
                    assert metrics(port)["mcpguard_catalog_cache_hits_total"] == 1
                    time.sleep(0.37)
                    assert exchange(port, message("tools/list", "expired"))[0] == 200
                    assert fixture.listed == 2


def isolation(binary, path, env):
    # Hold one actual upstream while another registered service stays available.
    with documents_server(HeldDocuments) as docs, documents_server(OperationsHandler) as ops:
        publish(path, entry("documents", docs, max_active=1), entry("arithmetic", ops, "add"))
        with gateway_process(binary, env=env) as port, ThreadPoolExecutor(2) as pool:
            active = hold(pool, port, "held")
            try:
                assert call(port, "documents__search")[0] == 503
                assert call(port, "arithmetic__add")[1]["result"]["structuredContent"]["total"] == 5
                assert metrics(port)['mcpguard_response_reason_total{reason="gateway_upstream_limit"}'] == 1
            finally:
                HeldDocuments.release.set()
            assert active.result()[0] == 200


def pins(database, key, port):
    with sqlite3.connect(database) as conn:
        return conn.execute("SELECT approved,pending FROM tool_pins_v1 WHERE tool=? AND port=?",
                            (key, port)).fetchone()


def approve(binary, database, digest, accepted):
    result = subprocess.run([binary, "--approve-route", str(database), "documents__search", digest],
                            capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) == accepted, result.stderr


def trust(binary, path, base_env):
    database = path.with_name("pins.sqlite3")
    policy = path.with_name("policy.json")
    policy.write_text(json.dumps({"rules": [{"id": "registered", "scope": "arguments",
        "tool": "documents__search", "action": "DENY", "pattern": "fixture-deny"}]}), encoding="utf-8")
    env = {**base_env, "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_BASELINES": str(database), "MCPGUARD_POLICY": str(policy)}
    headers = {"Authorization": "Bearer " + TOKEN}
    classic = {key: value for key, value in env.items() if key != "MCPGUARD_ROUTE_CONFIG"}
    with documents_server(DocumentsHandler) as docs, documents_server(AlternateDocuments) as replacement:
        with gateway_process(binary, docs, env=classic) as port:
            assert call(port, "documents__search", headers=headers)[0] == 200
        original = pins(database, "documents__search", docs)
        assert original and original[0] and original[1] is None

        publish(path, entry("documents", docs))
        with gateway_process(binary, env=env) as port:
            status, listing = exchange(port, message("tools/list", "first"), headers)
            assert status == 200 and listing["result"]["tools"] == []
            status, body = call(port, "documents__search", headers=headers)
            assert status == 403 and body["error"]["data"]["reason"] == "definition_quarantined"
            approved, pending = pins(database, "@registry/documents__search", 0)
            assert approved is None and pending
            approve(binary, database, "0" * 64, False)
            approve(binary, database, pending, True)
            assert call(port, "documents__search", headers=headers)[0] == 200
            status, body = call(port, "documents__search", query="fixture-deny", headers=headers)
            assert status == 403 and body["error"]["data"]["reason"] == "registered"
            with sqlite3.connect(database) as writer:
                writer.execute("BEGIN IMMEDIATE")
                status, body = call(port, "documents__search", headers=headers)
                assert status == 403 and body["error"]["data"]["reason"] == "baseline_unavailable"

        # The replacement advertises the same schema and description on a different port.
        publish(path, entry("documents", replacement))
        with gateway_process(binary, env=env) as port:
            status, body = call(port, "documents__search", headers=headers)
            assert status == 403 and body["error"]["data"]["reason"] == "definition_quarantined"
            previous, candidate = pins(database, "@registry/documents__search", 0)
            assert previous == pending and candidate and candidate != previous
            approve(binary, database, pending, False)
            approve(binary, database, candidate, True)
            status, result = call(port, "documents__search", headers=headers)
            assert status == 200 and result["result"]["structuredContent"]["hits"][0]["id"] == "ALT-001"
        assert pins(database, "documents__search", docs) == original


def run(binary):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "registry.json"
        env = {**env_for("/tmp/unused", "off"), "MCPGUARD_ROUTE_CONFIG": str(path), "MCPGUARD_METRICS": "on"}
        available(binary, path, env)
        cache_catalog(binary, path, env)
        isolation(binary, path, env)
        trust(binary, path, env)
    print("Registry namespace, isolation, scoped approval, rebinding quarantine and SQLite busy passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    run(parser.parse_args().binary)
