"""Check opt-in pin transitions, classic first trust, and failed commit isolation."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m3 import BASE, TOOL, MutableDocuments, approve, read_pin, state
from m4 import env_for
from u3_registry import TOKEN


def history(binary, database, upstream, expected=True):
    result = subprocess.run([binary, "--pin-history", str(database), TOOL, str(upstream)],
                            capture_output=True, text=True, timeout=5)
    assert (result.returncode == 0) == expected, result.stderr
    return json.loads(result.stdout) if expected else None


def scenario(binary, root, upstream):
    state()
    policy = root / "policy.json"
    policy.write_text('{"rules":[]}', encoding="utf-8")
    old_db, recorded = (root / name for name in ("classic.db", "history.db"))
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(old_db)}
    auth = {"Authorization": "Bearer " + TOKEN}
    call = message("tools/call", "search", name=TOOL, arguments={"query": "fixture"})

    with gateway_process(binary, upstream, env=env) as port:
        assert exchange(port, call, auth)[0] == 200
    original, _ = read_pin(old_db, upstream)
    assert original and history(binary, old_db, upstream, False) is None

    env["MCPGUARD_PIN_HISTORY"] = "on"
    env["MCPGUARD_FIRST_TRUST"] = "explicit"
    with gateway_process(binary, upstream, env=env) as port:
        assert exchange(port, call, auth)[0] == 200
        assert read_pin(old_db, upstream) == (original, None)
        assert history(binary, old_db, upstream) == []

    env["MCPGUARD_BASELINES"] = str(recorded)
    with gateway_process(binary, upstream, env=env) as port:
        assert exchange(port, call, auth)[0] == 403
        staged = history(binary, recorded, upstream)
        assert len(staged) == 1 and staged[0]["approved"] is None and staged[0]["pending"] == original
        assert staged[0]["changed_sections"] is None
        approve(binary, str(recorded), upstream, "0" * 64, False)
        assert history(binary, recorded, upstream) == staged
        approve(binary, str(recorded), upstream, original)
        approved = history(binary, recorded, upstream)
        assert len(approved) == 2 and approved[0]["old_pending"] == approved[0]["approved"] == original
        assert approved[0]["changed_sections"] == []
        assert exchange(port, call, auth)[0] == 200
        assert history(binary, recorded, upstream) == approved

        state({**BASE, "description": "New fixture definition"})
        with closing(sqlite3.connect(recorded, timeout=0)) as lock:
            lock.execute("BEGIN")
            lock.execute("SELECT * FROM tool_pins_v1").fetchall()
            code, reply = exchange(port, call, auth)
            assert code == 403 and reply["error"]["data"]["reason"] == "baseline_unavailable"
            assert history(binary, recorded, upstream) == approved
            lock.rollback()
        assert exchange(port, call, auth)[0] == 403
        drift = history(binary, recorded, upstream)
        changed = drift[0]
        assert len(drift) == 3 and changed["old_approved"] == changed["approved"] == original
        assert changed["pending"] and changed["pending"] != original
        assert changed["changed_sections"] == ["description"]

        state(None)
        assert exchange(port, call, auth)[0] == 403
        removed = history(binary, recorded, upstream)
        assert len(removed) == 4 and removed[0]["pending"] == "removed"
        assert removed[0]["changed_sections"] is None

    env.pop("MCPGUARD_PIN_HISTORY")
    with gateway_process(binary, upstream, env=env) as port:
        state()
        assert exchange(port, call, auth)[0] == 403
        assert len(history(binary, recorded, upstream)) == 5


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(MutableDocuments) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Classic compatibility, explicit first trust, durable pin history and rollback passed")
