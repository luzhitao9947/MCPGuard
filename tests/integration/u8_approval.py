"""Read and approve a real pending fingerprint through the role-separated control plane."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, request
from u3_registry import TOKEN, pins
from u3_registry_live import write
from u3_snapshot import HeldCatalog, reset_catalog, rpc, wait_for
from u8_roles_audit import READER


def approval(port, token, digest):
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
        body = json.dumps({"tool": "reader__search", "digest": digest})
        conn.request("POST", "/approve", body, {"Authorization": "Bearer " + token,
                                                "Content-Type": "application/json"})
        response = conn.getresponse()
        wire = response.read()
        return response.status, json.loads(wire) if response.status == 202 else None


def scenario(binary, root, upstream):
    reset_catalog()
    initial, database, policy, baseline = (root / name for name in ("start.json", "routes.db", "policy.json", "pins.db"))
    write(initial, upstream, "A", "C1", ["search", "summary"])
    policy.write_text('{"rules":[]}', encoding="utf-8")
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(initial),
           "MCPGUARD_ROUTE_RELOAD": str(initial), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "MCPGUARD_ADMIN_READ_TOKEN": READER, "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
           "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_POLICY": str(policy)}
    with gateway_process(binary, env=env) as port:
        assert rpc(port, "tools/call", token=TOKEN)[0] == 403
        pending = pins(baseline, "@registry/reader__search", 0)[1]
        assert pending
        wait_for(lambda: any(item["pending"] == pending for item in request(admin, "/pins", token=READER)[1]))
        assert approval(admin, READER, pending)[0] == 403
        assert approval(admin, ADMIN, "unsafe")[0] == 400

        def submit(digest, outcome):
            ticket = None
            end = time.monotonic() + 2
            while time.monotonic() < end:
                status, body = approval(admin, ADMIN, digest)
                if status != 409:
                    assert status == 202, status
                    ticket = body["ticket"]
                    break
                time.sleep(0.01)
            assert ticket
            wait_for(lambda: request(admin, "/state")[1]["completed"] == ticket)
            assert request(admin, "/state")[1]["result"] == outcome

        submit("0" * 64, "rejected")
        assert rpc(port, "tools/call", token=TOKEN)[0] == 403
        with closing(sqlite3.connect(baseline)) as db:
            db.execute("CREATE TRIGGER reject_pins_fixture BEFORE INSERT ON route_control_audit_v1 "
                       "BEGIN SELECT raise(ABORT,'fixture'); END")
            db.commit()
        submit(pending, "rejected")
        assert pins(baseline, "@registry/reader__search", 0) == (None, pending)
        with closing(sqlite3.connect(baseline)) as db:
            db.execute("DROP TRIGGER reject_pins_fixture")
            db.commit()
        submit(pending, "published")
        assert rpc(port, "tools/call", token=TOKEN)[0] == 200
        wait_for(lambda: any(item["approved"] == pending for item in request(admin, "/pins", token=READER)[1]))
    with closing(sqlite3.connect(baseline)) as db:
        assert db.execute("SELECT operation,actor,outcome FROM route_control_audit_v1").fetchall() == [
            ("approve", "administrator", "published")]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(directory), upstream)
    print("Fingerprint view, read-only authorization, atomic approval audit and real tool call passed")
