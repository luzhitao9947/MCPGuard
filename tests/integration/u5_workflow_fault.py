"""Compare real fault outcomes for the same workflow under reordered RPC arrivals."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from u3_fault_snapshot import write
from u3_multitool import MultiDocuments, reset


def run_order(port, prefix, order):
    def run(index):
        request = message("tools/call", f"{prefix}-{index}", name="reader__search", arguments={"query": "fixture"})
        request["params"]["_meta"]["mcpguard.experiment"] = {
            "experimentId": "fixture", "logicalTaskId": "scan", "logicalOperationId": f"op-{index}",
            "workflowStepId": "lookup", "attemptId": "1"}
        status, response = exchange(port, request)
        assert status in (200, 503)
        assert response["id"] == request["id"]
        return index, status

    with ThreadPoolExecutor(4) as pool:
        return dict(pool.map(run, order))


def scenario(binary, root, upstream):
    reset()
    config, trace = (root / name for name in ("config.json", "trace.jsonl"))
    write(config, upstream, "C", "F", [{"id": "workflow-rule", "direction": "request",
          "action": "http", "value": 503, "injectionPoint": "pre_request",
          "selectionKey": "workflow", "probabilityBps": 5000}])
    env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(config),
           "MCPGUARD_TRACE_LOG": str(trace)}
    env.pop("MCPGUARD_FAULT_CONFIG")
    with gateway_process(binary, env=env) as port:
        first = run_order(port, "first", list(range(24)))
        again = run_order(port, "again", list(reversed(range(24))))
        assert first == again and set(first.values()) == {200, 503}
        request = message("tools/call", "without-context", name="reader__search", arguments={"query": "fixture"})
        assert exchange(port, request)[0] == 200
    hits = {f"op-{index}" for index, status in first.items() if status == 503}
    expected = sum(status == 200 for status in first.values()) * 2 + 1
    assert len(MultiDocuments.business) == expected
    data = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    observed = [row["attributes"] for row in data if row["event"] == "mcp.fault.evaluate"]
    assert len(observed) == 2 * len(hits)
    assert {item["fault.logical_operation_id"] for item in observed} == hits
    assert all(item["fault.experiment_id"] == "fixture" and item["fault.logical_task_id"] == "scan"
               and item["fault.workflow_step_id"] == "lookup" and item["fault.attempt_id"] == "1"
               for item in observed)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(MultiDocuments, backlog=16) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Reordered concurrent workflow kept its actual fault outcomes and trace identity")
