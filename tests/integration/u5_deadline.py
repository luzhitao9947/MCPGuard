"""Verify a shared absolute deadline across full-mode preflight and business HTTP."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval, multi_entry
from u3_registry import TOKEN, pins, publish
from u3_snapshot import HeldCatalog, reset_catalog, rpc


def scenario(binary, root, upstream):
    reset_catalog()
    config, policy, database, trace = (root / name for name in (
        "routes.json", "policy.json", "pins.db", "trace.jsonl"))
    publish(config, multi_entry(upstream))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(config), "MCPGUARD_SECURITY": "full",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database),
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_DEADLINE_MS": "900", "MCPGUARD_TRACE_LOG": str(trace)}
    trace_id = "de" * 16
    with gateway_process(binary, env=env) as port, ThreadPoolExecutor(1) as pool:
        assert rpc(port, token=TOKEN)[0] == 200
        pending = pins(database, "@registry/reader__search", 0)[1]
        approval(binary, database, "reader__search", pending)
        HeldCatalog.hold_listing.set()
        step = pool.submit(rpc, port, "tools/call", "held", TOKEN, trace_id=trace_id)
        try:
            assert HeldCatalog.listing_entered.wait(1.2)
            time.sleep(0.25)
            HeldCatalog.finish_listing.set()
            assert HeldCatalog.entered.wait(1.2)
            status, _, body = step.result(timeout=2)
            assert status == 504 and body["error"]["message"] == "Gateway request deadline exceeded"
        finally:
            HeldCatalog.finish_listing.set()
            HeldCatalog.release.set()
        assert HeldCatalog.business == ["search"]

    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    related = [row for row in rows if row["trace_id"] == trace_id]
    upstream_spans = {row["attributes"]["mcp.method"]: row["attributes"]["mcp.upstream.timeout_ms"]
                      for row in related if row["event"] == "mcp.upstream.request"}
    assert 0 < upstream_spans["tools/call"] <= upstream_spans["tools/list"] - 180 <= 720, upstream_spans
    server = next(item["attributes"] for item in related if item["event"] == "mcp.gateway.receive")
    assert server["mcp.tool.outcome"] == "unknown"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Remaining transport budget and unknown outcome passed")
