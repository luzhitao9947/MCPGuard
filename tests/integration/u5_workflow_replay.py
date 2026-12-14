"""Replay selected fault decisions from a real audit into a different wire order."""
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from tools.fault_replay_plan import plan
from u3_fault_snapshot import write
from u3_multitool import MultiDocuments, multi_entry, reset
from u3_snapshot import write_version
from u5_workflow_fault import run_order


def scenario(binary, root, upstream):
    reset()
    route, trace = root / "route.json", root / "audit.jsonl"
    env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_TRACE_LOG": str(trace)}
    env.pop("MCPGUARD_FAULT_CONFIG")
    write(route, upstream, "trial", "probabilistic", [
        {"id": "pilot", "direction": "request", "action": "http", "value": 503,
         "injectionPoint": "pre_request", "selectionKey": "workflow", "probabilityBps": 5000}])
    with gateway_process(binary, env=env) as port:
        outcomes = run_order(port, "sample", range(24))
    assert set(outcomes.values()) == {200, 503}
    rules = plan(json.loads(line) for line in trace.read_text().splitlines())
    assert len(rules["rules"]) == sum(status == 503 for status in outcomes.values())
    archive = root / "replay.json"
    archive.write_text(json.dumps(rules, separators=(",", ":")))
    write_version(route, "replayed", multi_entry(upstream))
    env["MCPGUARD_FAULT_CONFIG"] = str(archive)
    with gateway_process(binary, env=env) as port:
        repeated = run_order(port, "recorded", reversed(range(24)))
    assert repeated == outcomes


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(MultiDocuments, backlog=16) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Recorded workflow plan reproduced exact applied decisions across wire IDs")
