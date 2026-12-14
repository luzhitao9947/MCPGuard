"""Verify bounded catalog retries and one business dispatch through real sockets."""
import json
from pathlib import Path
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m3 import MutableDocuments, state
from m4 import env_for
from agents.deterministic import message
from u1_capacity import exchange, lookup


class RetryFixture(MutableDocuments):
    arrivals = {}

    def fixture_reply(self, request_id, method, params):
        arrivals = type(self).arrivals.setdefault(request_id, [])
        arrivals.append(time.monotonic())
        if method == "tools/call" or request_id != "recovers" or len(arrivals) <= 2:
            self.reply(request_id, error={"code": -32603, "message": "Fixture transient failure"}, status=503)
        else:
            super().fixture_reply(request_id, method, params)


def scenario(binary, root, upstream):
    state()
    RetryFixture.arrivals = {}
    trace = root / "trace.jsonl"
    env = {**env_for("", "off"), "MCPGUARD_CATALOG_RETRIES": "2", "MCPGUARD_TRACE_LOG": str(trace)}
    with gateway_process(binary, upstream, env=env) as port:
        assert exchange(port, message("tools/list", "recovers"))[0] == 200
        times = RetryFixture.arrivals["recovers"]
        assert len(times) == 3 and times[1] - times[0] >= 0.038 and times[2] - times[1] >= 0.078, times
        assert exchange(port, message("tools/list", "exhausts"))[0] == 503
        assert len(RetryFixture.arrivals["exhausts"]) == 3
        assert lookup(port, "business")[0] == 503
        assert len(RetryFixture.arrivals["business"]) == 1

    with gateway_process(binary, upstream, env={**env, "MCPGUARD_DEADLINE_MS": "25"}) as port:
        status, _, _ = exchange(port, message("tools/list", "short"))
        assert status in (503, 504), status
        assert len(RetryFixture.arrivals["short"]) == 1

    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    retries = [row["attributes"]["mcp.retry.count"] for row in rows if row["event"] == "mcp.gateway.receive"
               and "mcp.retry.count" in row["attributes"]]
    assert retries == [2, 2], retries


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, documents_server(RetryFixture) as upstream:
        scenario(sys.argv[1], Path(tmp), upstream)
    print("Bounded catalog retry, backoff, deadline and single business dispatch passed")
