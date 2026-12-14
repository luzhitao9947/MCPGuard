"""Exercise explicit 16/32/64-tool budgets through real paginated upstreams."""
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from threading import Barrier
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import process_sample


class Catalog(DocumentsHandler):
    tools = []
    page_visits = []
    executed = []
    rendezvous = None
    mode = "healthy"

    def dispatch(self, request):
        identity, params = request["id"], request["params"]
        if request["method"] == "tools/call":
            self.executed.append(params["name"])
            self.reply(identity, result={"content": []})
            return
        assert request["method"] == "tools/list"
        cursor = int(params.get("cursor", "0"))
        self.page_visits.append(cursor)
        if self.rendezvous is not None and cursor == 0:
            self.rendezvous.wait(timeout=1.5)
        if self.mode == "fail":
            self.reply(identity, error={"code": -32000, "message": "Synthetic catalog unavailable"}, status=503)
            return
        width = max(1, len(self.tools) // 4)
        names = self.tools[cursor:cursor + width]
        if self.mode == "duplicate" and cursor:
            names = [self.tools[0], *names[1:]]
        page = {"tools": [{"name": name, "description": "changed" if self.mode == "drift" and name == self.tools[-1]
                           else "fixture", "inputSchema": {"type": "object", "additionalProperties": False}} for name in names]}
        if cursor + width < len(self.tools):
            page["nextCursor"] = str(cursor + width)
        self.reply(identity, result=page)


class Primary(Catalog):
    pass


class Secondary(Catalog):
    pass


def verify(binary, directory, count):
    directory.mkdir()
    routes, database, policy = (directory / name for name in ("routes.json", "pins.sqlite", "policy.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    Primary.tools = [f"tool-{i:02d}" for i in range(count)]
    Secondary.tools = ["side"]
    for fixture in (Primary, Secondary):
        fixture.page_visits = []
        fixture.executed = []
        fixture.mode = "healthy"
    auth = {"Authorization": "Bearer " + TOKEN}
    with documents_server(Primary) as left, documents_server(Secondary) as right:
        def configure(budget):
            publish(routes, {"id": "large", "port": left, "protocol": "2026-07-28", "tools": Primary.tools, **budget},
                    entry("side", right, "side"))

        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_BASELINES": str(database),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_CATALOG_PAGES": "4"}
        if count == 16:
            for invalid in ({}, {"tool_budget": 65}, {"tool_budget": 15}):
                configure(invalid)
                rejected = subprocess.run([binary, "0"], env=env, capture_output=True, timeout=20)
                assert rejected.returncode and b"route configuration" in rejected.stderr
        configure({"tool_budget": count})
        with gateway_process(binary, env=env, include_pid=True) as (port, pid):
            def listing():
                status, response = exchange(port, message("tools/list", "catalog"), auth)
                assert status == 200, (status, response)
                return {tool["name"] for tool in response["result"]["tools"]}

            Primary.rendezvous = Secondary.rendezvous = Barrier(2)
            try:
                assert not listing()
            finally:
                Primary.rendezvous = Secondary.rendezvous = None
            approved = {"large__" + name for name in Primary.tools} | {"side__side"}
            for name in sorted(approved):
                approval(binary, database, name, pins(database, "@registry/" + name, 0)[1])
            assert listing() == approved
            selected = "large__" + Primary.tools[-1]
            Primary.page_visits.clear()

            def call(identity):
                return exchange(port, message("tools/call", identity, name=selected, arguments={}), auth)

            elapsed = []
            for i in range(5):
                start = time.monotonic_ns()
                assert call(f"actual-{i}")[0] == 200
                elapsed.append((time.monotonic_ns() - start) / 1e6)
            assert len(Primary.page_visits) == 20 and Primary.executed == [Primary.tools[-1]] * 5
            Primary.mode = "drift"
            assert call("drift")[0] == 403
            assert len(Primary.executed) == 5
            Primary.mode = "duplicate"
            assert listing() == {"side__side"}
            Primary.mode = "healthy"
            Secondary.mode = "fail"
            assert listing() == approved - {"side__side", selected}
            return {"budget": count, "approved": len(approved), "parallel_first_pages": 2,
                    "preflight_pages": 20, "preflight_calls": 5, "median_call_ms": median(elapsed),
                    "peak_rss_kib": process_sample(pid)["peak_rss_kib"],
                    "default_cap_checked": count == 16, "isolated_duplicate": True, "quarantined_drift": True}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcpguard-p4-catalog-") as tmp:
        print(json.dumps([verify(sys.argv[1], Path(tmp) / str(count), count) for count in (16, 32, 64)]))
