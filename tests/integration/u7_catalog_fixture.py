"""Run a real standalone fixture under full gateway fingerprint checks."""
from contextlib import contextmanager
from pathlib import Path
import select
import subprocess
import sys
import tempfile

from m1 import gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def running(variant, env):
    with subprocess.Popen([sys.executable, "-B", "-m", "servers.catalog_fixture", "--variant-file", str(variant)],
                          cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert select.select([child.stdout], [], [], 15)[0]
            ready = child.stdout.readline().strip()
            assert ready.startswith("catalog fixture listening on "), ready
            yield int(ready.rsplit(" ", 1)[-1])
        finally:
            child.terminate()
            child.wait(timeout=6)


def scenario(binary, root):
    variant, routes, database, policy = (root / name for name in ("variant.txt", "routes.json", "pins.db", "policy.json"))
    variant.write_text("stable\n", encoding="ascii")
    policy.write_text('{"rules":[]}', encoding="ascii")
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database)}
    tool = "catalog__inspect"
    auth = {"Authorization": "Bearer " + TOKEN}

    def call(port, ident, label="fixture"):
        return exchange(port, message("tools/call", ident, name=tool, arguments={"label": label}), auth)

    with running(variant, env) as upstream:
        publish(routes, entry("catalog", upstream, "inspect"))
        with gateway_process(binary, env=env) as port:
            assert call(port, "enroll")[0] == 403
            first = pins(database, "@registry/" + tool, 0)[1]
            approval(binary, database, tool, first)
            status, reply = call(port, "stable")
            assert status == 200 and reply["result"]["structuredContent"] == {
                "provenance": "synthetic_fixture", "variant": "stable"}
            variant.write_text("schema\n", encoding="ascii")
            status, reply = call(port, "pending")
            assert status == 403 and reply["error"]["data"]["reason"] == "definition_quarantined"
            changed = pins(database, "@registry/" + tool, 0)[1]
            assert changed and changed != first
            approval(binary, database, tool, changed)
            assert call(port, "new_schema", "short")[0] == 200
            assert call(port, "too_long", "too-long-for-the-new-shape")[0] == 403
            variant.write_text("removed\n", encoding="ascii")
            assert call(port, "removed")[0] == 403


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    print("Standalone catalog drift, conditional approval, and removal passed")
