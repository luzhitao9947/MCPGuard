"""Exercise bounded metrics and queue spans with real gateway activity."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u1_capacity import HeldDocuments
from u3_approval_worker import metric
from u3_registry import TOKEN
from u3_snapshot import wait_for
from agents.deterministic import exchange, message


def scenario(binary, root, upstream):
    HeldDocuments.release.clear()
    HeldDocuments.count = 0
    policy, faults, trace = (root / name for name in ("policy.json", "faults.json", "trace.jsonl"))
    policy.write_text(json.dumps({"rules": [{"id": "fixture_deny", "scope": "arguments",
                                            "action": "DENY", "pattern": "fixture-deny"}]}), encoding="utf-8")
    faults.write_text(json.dumps({"rules": [{"id": "local_fault", "direction": "response",
                                            "action": "http", "value": 503, "requestId": "fault"}]}), encoding="utf-8")
    with closing(socket.socket()) as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        export_port = unavailable.getsockname()[1]
        env = {**env_for(faults), "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on", "MCPGUARD_MAX_ACTIVE": "1",
               "MCPGUARD_MAX_QUEUE": "2", "MCPGUARD_QUEUE_MS": "3000", "MCPGUARD_CIRCUIT_FAILURES": "1",
               "MCPGUARD_CIRCUIT_OPEN_MS": "3000", "MCPGUARD_TRACE_LOG": str(trace),
               "MCPGUARD_OTLP_PORT": str(export_port)}
        auth = {"Authorization": "Bearer " + TOKEN}

        def operation(port, ident, query="demo"):
            return exchange(port, message("tools/call", ident, name="documents__search", arguments={"query": query}),
                            auth)[0]

        with gateway_process(binary, upstream, env=env) as port, ThreadPoolExecutor(2) as executor:
            held = executor.submit(operation, port, "held", "hold-data")
            try:
                with HeldDocuments.entered:
                    assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == 1, timeout=2)
                queued = executor.submit(operation, port, "queued")
                wait_for(lambda: metric(port, "mcpguard_proxy_queued_requests") == 1)
            finally:
                HeldDocuments.release.set()
            assert held.result() == queued.result() == 200
            assert operation(port, "blocked", "fixture-deny") == 403
            assert operation(port, "fault") == 503
            assert metric(port, 'mcpguard_circuit_breaker_state{server="documents"}') == 0
            assert operation(port, "upstream-busy", "upstream_busy") == 503
            assert metric(port, 'mcpguard_circuit_breaker_state{server="documents"}') == 1

            assert metric(port, "mcpguard_request_duration_us_count") == 4
            assert metric(port, "mcpguard_request_duration_us_sum") > 0
            assert metric(port, "mcpguard_upstream_duration_us_count") == 4
            assert metric(port, "mcpguard_queue_duration_us_count") == 1
            assert metric(port, "mcpguard_queue_duration_us_sum") > 0
            assert metric(port, 'mcpguard_security_decisions_total{decision="deny"}') == 1
            assert metric(port, 'mcpguard_security_decisions_total{decision="allow"}') >= 4
            assert metric(port, "mcpguard_fault_injected_total") == 1
            assert metric(port, "mcpguard_retries_total") == 0
            wait_for(lambda: metric(port, "mcpguard_telemetry_export_failure_total") > 0)

    spans = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    queue = [item for item in spans if item["event"] == "mcp.gateway.queue"]
    assert len(queue) == 1 and queue[0]["duration_us"] > 0
    assert any(item["event"] == "mcp.gateway.receive" and item["span_id"] == queue[0]["parent_span_id"]
               for item in spans)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(HeldDocuments) as upstream:
        scenario(sys.argv[1], Path(temp), upstream)
    print("Lifecycle metrics, circuit state, failed exports and queue span passed")
