"""Verify local management authentication, operation receipts and data-plane separation."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_config import rejected
from u3_registry import TOKEN
from u3_registry_live import exchange, names, write
from u3_snapshot import HeldCatalog, reset_catalog, state, wait_for


ADMIN = "fixture-admin-token-that-is-separate"


def request(port, path, method="GET", token=ADMIN, origin=None, body=None):
    headers = {"Connection": "close"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin:
        headers["Origin"] = origin
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
        client.request(method, path, body, headers)
        response = client.getresponse()
        raw = response.read()
        parsed = json.loads(raw) if response.getheader("Content-Type") == "application/json" else None
        return response.status, parsed


def finish(port, command, expected):
    status, body = request(port, command, "POST")
    assert status == 202, (status, body)
    ticket = body["ticket"]
    wait_for(lambda: request(port, "/state")[1]["completed"] == ticket)
    status, snapshot = request(port, "/state")
    assert status == 200 and snapshot["result"] == expected and snapshot["submitted"] == ticket
    return snapshot


def scenario(binary, root, upstream):
    reset_catalog()
    startup, candidate, database, revoke = (
        root / name for name in ("start.json", "next.json", "routes.db", "revoke.json"))
    write(startup, upstream, "A", "C1", ["search", "summary"])
    write(candidate, upstream, "B", "C1", ["search", "summary"])
    revoke.write_text('["reader__search"]', encoding="utf-8")
    with closing(socket.socket()) as reserved:
        reserved.bind(("127.0.0.1", 0))
        admin_port = reserved.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(startup),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_REVOKE": str(revoke), "MCPGUARD_ADMIN_PORT": str(admin_port),
           "MCPGUARD_ADMIN_TOKEN": ADMIN, "MCPGUARD_TOKEN": TOKEN}
    rejected(binary, {**env, "MCPGUARD_ADMIN_TOKEN": TOKEN}, "0")
    with gateway_process(binary, env=env) as port:
        assert request(admin_port, "/state", token=None)[0] == 401
        assert request(admin_port, "/reload", "POST", TOKEN)[0] == 401
        assert request(admin_port, "/reload", "POST", origin="https://other.invalid")[0] == 403
        assert request(admin_port, "/reload")[0] == 405
        assert request(admin_port, "/reload", "POST", body="x")[0] == 400
        assert request(port, "/reload", "POST")[0] == 404
        assert request(admin_port, "/mcp", "POST")[0] == 404
        assert state(database) == ("A", None)
        assert request(admin_port, "/state")[1]["result"] == "idle"

        with closing(sqlite3.connect(database, timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            assert finish(admin_port, "/reload", "rejected")["config_version"] == "A"
            lock.rollback()
        assert finish(admin_port, "/reload", "published")["config_version"] == "B"
        assert finish(admin_port, "/revoke", "published")["revoked_tools"] == 1
        assert exchange(port, "tools/call")[2]["error"]["data"]["reason"] == "tool_revoked"
        assert names(exchange(port, "tools/list")) == ["reader__summary"]
        assert finish(admin_port, "/rollback", "published")["config_version"] == "A"
        assert exchange(port, "tools/call")[0] == 403


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Management authentication, data-plane isolation, and publication receipts passed")
