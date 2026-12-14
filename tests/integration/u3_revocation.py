"""Exercise durable revocation independently of the request's route snapshot."""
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
from m2 import StreamFixture, cancelled, stream_connection
from m4 import env_for
from u3_approval_worker import metric
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins, publish
from u3_registry_live import exchange, names, write
from u3_snapshot import HeldCatalog, reset_catalog, state, wait_for


def revoke(port, pid, outcome):
    key = f'mcpguard_revocation_total{{outcome="{outcome}"}}'
    before = metric(port, key)
    os.kill(pid, signal.SIGUSR2)
    wait_for(lambda: metric(port, key) == before + 1)


def expect_blocked(response):
    assert response[0] == 403
    assert response[2]["error"]["data"]["reason"] == "tool_revoked", response


def scenario(binary, root, upstream):
    reset_catalog()
    startup, candidate, revoke_file, database, approvals, policy = (
        root / name for name in ("start.json", "next.json", "revocations.json", "routes.db", "pins.db", "policy.json"))
    write(startup, upstream, "A", "C1", ["search", "summary"])
    write(candidate, upstream, "B", "C1", ["search", "summary"])
    policy.write_text('{"rules":[]}', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(startup),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_REVOKE": str(revoke_file), "MCPGUARD_METRICS": "on",
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_BASELINES": str(approvals), "MCPGUARD_POLICY": str(policy)}
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert names(exchange(port, "tools/list")) == []
        for tool in ("reader__search", "reader__summary"):
            approval(binary, approvals, tool, pins(approvals, "@registry/" + tool, 0)[1])
        change(port, pid, signal.SIGHUP, "published")
        revoke_file.write_text(json.dumps(["reader__search"]), encoding="utf-8")
        with closing(sqlite3.connect(database, timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            revoke(port, pid, "rejected")
            assert exchange(port, "tools/call")[0] == 200
            lock.rollback()

        with ThreadPoolExecutor(2) as pool:
            held = pool.submit(exchange, port, "tools/call", "search", "held")
            try:
                assert HeldCatalog.entered.wait(1.2)
                HeldCatalog.hold_listing.set()
                listing = pool.submit(exchange, port, "tools/list")
                assert HeldCatalog.listing_entered.wait(1.2)
                revoke(port, pid, "published")
                expect_blocked(held.result(timeout=1))
                business = list(HeldCatalog.business)
                expect_blocked(exchange(port, "tools/call"))
                assert HeldCatalog.business == business
            finally:
                HeldCatalog.release.set()
                HeldCatalog.finish_listing.set()
            assert names(listing.result()) == ["reader__summary"]

        revoke_file.write_text(json.dumps(["reader__summary", "../invalid"]), encoding="utf-8")
        revoke(port, pid, "rejected")
        assert exchange(port, "tools/call", "summary")[0] == 200
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT tool FROM route_revocations_v1").fetchall() == [("reader__search",)]
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A", None)
        expect_blocked(exchange(port, "tools/call"))

    env.pop("MCPGUARD_REVOKE")
    with gateway_process(binary, env=env) as port:
        expect_blocked(exchange(port, "tools/call"))
        assert names(exchange(port, "tools/list")) == ["reader__summary"]


def streaming(binary, root, upstream):
    route, candidate, database = (root / name for name in ("stream.json", "stream-revoke.json", "stream.db"))
    publish(route, entry("operations", upstream, "add"))
    candidate.write_text('["operations__add"]', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_ROUTE_RELOAD": str(route),
           "MCPGUARD_ROUTE_STATE": str(database), "MCPGUARD_REVOKE": str(candidate),
           "MCPGUARD_METRICS": "on"}
    cancelled.clear()
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        with stream_connection(port, "cancel") as conn:
            reply = conn.getresponse()
            first = reply.readline()
            assert reply.status == 200 and first.startswith(b"data: "), (reply.status, first)
            assert json.loads(first[6:])["method"] == "notifications/progress"
            revoke(port, pid, "published")
            try:
                trailing = reply.read()
            except http.client.IncompleteRead as error:
                trailing = error.partial
            assert not trailing.strip()
            assert cancelled.wait(1.5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
        with documents_server(StreamFixture) as stream_port:
            streaming(sys.argv[1], Path(temp), stream_port)
    print("Revocation atomic failure, active request interruption, rollback and restart passed")
