"""Read-only administration and atomic audit publication through real HTTP and SQLite."""
from contextlib import closing
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, finish, request
from u3_config import rejected
from u3_policy_snapshot import change
from u3_registry import TOKEN
from u3_registry_live import write
from u3_snapshot import HeldCatalog, state


READER = "fixture-read-token-that-is-separate"


def audit(database):
    with closing(sqlite3.connect(database)) as db:
        return db.execute("SELECT operation, actor, outcome FROM route_control_audit_v1 ORDER BY seq").fetchall()


def scenario(binary, root, upstream):
    initial, candidate, database = (root / name for name in ("start.json", "next.json", "routes.db"))
    write(initial, upstream, "A", "C1", ["search", "summary"])
    write(candidate, upstream, "B", "C1", ["search", "summary"])
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(initial),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "MCPGUARD_ADMIN_READ_TOKEN": READER, "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on"}
    rejected(binary, {**env, "MCPGUARD_ADMIN_READ_TOKEN": ADMIN}, "0")
    with gateway_process(binary, env=env) as port:
        assert request(admin, "/state", token=READER)[0] == 200
        assert request(admin, "/reload", "POST", token=READER)[0] == 403
        assert request(admin, "/rollback", "POST", token=READER)[0] == 403
        assert audit(database) == []
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TRIGGER reject_audit_fixture BEFORE INSERT ON route_control_audit_v1 "
                       "WHEN new.outcome='published' BEGIN SELECT raise(ABORT,'fixture'); END")
            db.commit()
        assert finish(admin, "/reload", "rejected")["config_version"] == "A"
        assert state(database) == ("A", None)
        assert audit(database) == [("reload", "administrator", "rejected")]
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TRIGGER reject_audit_fixture")
            db.commit()
        assert finish(admin, "/reload", "published")["config_version"] == "B"
        assert audit(database)[-1] == ("reload", "administrator", "published")
        assert request(port, "/state", token=READER)[0] == 404
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert request(admin, "/state", token=READER)[1]["config_version"] == "B"
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A", None)
        assert audit(database)[-1] == ("rollback", "local_signal", "published")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(directory), upstream)
    print("Read-only role, persistent audit, rollback on audit failure and restart passed")
