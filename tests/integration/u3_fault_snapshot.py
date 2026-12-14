"""Test versioned downstream fault behavior through real loopback HTTP."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_config import rejected
from u3_multitool import multi_entry
from u3_policy_snapshot import change
from u3_registry import TOKEN
from u3_snapshot import HeldCatalog, reset_catalog, rpc, state


def write(path, upstream, version, rule_version, rules):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"schema_version": 2, "config_version": version,
                                      "fault_rule_version": rule_version, "faults": {"seed": 11, "rules": rules},
                                      "upstreams": [multi_entry(upstream, max_active=4)]}), encoding="utf-8")
    temporary.replace(path)


def scenario(binary, root, upstream):
    reset_catalog()
    startup, candidate, database = (root / name for name in ("startup.json", "next.json", "routes.db"))
    old_rules = [{"id": "old", "direction": "response", "tool": "reader__search",
                  "requestId": "probe", "limit": 1, "action": "http", "value": 503}]
    new_rules = [{"id": "new", "direction": "response", "tool": "reader__search",
                  "limit": 2, "action": "http", "value": 503}]
    write(startup, upstream, "A", "F1", old_rules)
    env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(startup),
           "MCPGUARD_ROUTE_STATE": str(database), "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on"}
    rejected(binary, env, "0")
    env.pop("MCPGUARD_FAULT_CONFIG")
    rejected(binary, {**env, "MCPGUARD_FAULTS": "off"}, "0")
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert rpc(port, "tools/call", "probe", TOKEN)[:2] == (503, "A")
        write(candidate, upstream, "A2", "F1", old_rules)
        change(port, pid, signal.SIGHUP, "published")
        assert rpc(port, "tools/call", "probe", TOKEN)[:2] == (200, "A2")

        for version, rules in (("F1", new_rules), ("F2", [{**new_rules[0], "tool": "reader__missing"}]),
                               ("F2", [{**new_rules[0], "limti": 2}])):
            write(candidate, upstream, "invalid", version, rules)
            change(port, pid, signal.SIGHUP, "rejected")
            assert state(database) == ("A2", "A")

        write(candidate, upstream, "B", "F2", new_rules)
        with closing(sqlite3.connect(database, timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            change(port, pid, signal.SIGHUP, "rejected")
            assert rpc(port, "tools/call", "busy", TOKEN)[:2] == (200, "A2")
            lock.rollback()

        with ThreadPoolExecutor(1) as pool:
            old = pool.submit(rpc, port, "tools/call", "held", TOKEN)
            try:
                assert HeldCatalog.entered.wait(1.2)
                change(port, pid, signal.SIGHUP, "published")
                assert not old.done()
                assert state(database) == ("B", "A2")
                assert rpc(port, "tools/call", "fresh", TOKEN)[:2] == (503, "B")
            finally:
                HeldCatalog.release.set()
            assert old.result()[:2] == (200, "A2")
        assert rpc(port, "tools/call", "second", TOKEN)[:2] == (503, "B")
        assert rpc(port, "tools/call", "exhausted", TOKEN)[:2] == (200, "B")

    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        assert rpc(port, "tools/call", "restart", TOKEN)[:2] == (503, "B")
        change(port, pid, signal.SIGUSR1, "published")
        assert state(database) == ("A2", None)
        assert rpc(port, "tools/call", "after", TOKEN)[:2] == (200, "A2")
        assert rpc(port, "tools/call", "probe", TOKEN)[:2] == (503, "A2")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Fault version publication, preserved hit limit, in-flight isolation, and rollback passed")
