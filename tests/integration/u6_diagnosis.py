"""Collect real gateway observations, then assess a label-blind classifier."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u1_capacity import HeldDocuments
from u3_approval_worker import metric
from u3_registry import TOKEN
from agents.deterministic import exchange, message
from tools.diagnosis_eval import evaluate


ROOT = Path(__file__).resolve().parents[2]
ADMISSION = 'mcpguard_response_reason_total{reason="gateway_global_limit"}'
DEADLINE = 'mcpguard_response_reason_total{reason="gateway_request_deadline"}'


def run_case(binary, root, identifier, condition, upstream):
    policy, config, trace = (root / f"{identifier}-{name}" for name in ("policy.json", "faults.json", "trace.jsonl"))
    policy.write_text(json.dumps({"rules": [{"id": "fixture_policy", "scope": "arguments",
                                            "action": "DENY", "pattern": "fixture-deny"}]}), encoding="utf-8")
    rule = {"id": "fixture_fault", "direction": "response", "action": "http", "value": 503, "requestId": "fault"}
    config.write_text(json.dumps({"rules": [rule] if condition == "gateway_response" else []}), encoding="utf-8")
    env = {**env_for(config), "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy),
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_MAX_ACTIVE": "1", "MCPGUARD_METRICS": "on",
           "MCPGUARD_TRACE_LOG": str(trace)}
    trace_id = f"{int(identifier):032x}"

    def rpc(port, query, carrier=None):
        headers = {"Authorization": "Bearer " + TOKEN}
        if carrier:
            headers["traceparent"] = f"00-{carrier}-1234567890abcdef-01"
        return exchange(port, message("tools/call", query, name="documents__search", arguments={"query": query}),
                        headers)
    values = {"upstream_http": "upstream_busy", "policy": "fixture-deny", "gateway_response": "fault"}
    with gateway_process(binary, upstream, env=env) as port, ThreadPoolExecutor(1) as pool:
        held = None
        try:
            if condition == "pressure":
                HeldDocuments.count = 0
                HeldDocuments.release.clear()
                held = pool.submit(rpc, port, "hold-case")
                with HeldDocuments.entered:
                    assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == 1, timeout=2)
            before = (metric(port, ADMISSION), metric(port, DEADLINE))
            started = time.monotonic_ns()
            status, _ = rpc(port, values.get(condition, "probe"), trace_id)
            elapsed = (time.monotonic_ns() - started) / 1e6
            after = (metric(port, ADMISSION), metric(port, DEADLINE))
        finally:
            HeldDocuments.release.set()
        if held:
            assert held.result()[0] == 200
    return {"case": identifier, "http": {"status": status, "elapsed_ms": elapsed},
            "trace": selected_spans(trace, trace_id),
            "metrics": {"admission_rejections": after[0] - before[0], "gateway_deadlines": after[1] - before[1]}}


def selected_spans(trace, trace_id):
    spans = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    spans = [row for row in spans if row["trace_id"] == trace_id]
    return {"policy_denied": any(row["event"] == "mcp.security.inspect" and
                                 row["attributes"].get("mcp.security.decision") == "DENY" for row in spans),
            "upstream": [{"status": row["attributes"].get("http.response.status_code", 0),
                          "server": row["attributes"].get("mcp.upstream.name"),
                          "failed": row["failed"]}
                         for row in spans if row["event"] == "mcp.upstream.request"]}


def network_observation(binary, root):
    trace = root / "isolated-network.jsonl"
    command = [sys.executable, "-B", "-m", "network_lab.run", "--gateway", binary, "--profile", "loss",
               "--trace-file", str(trace)]
    report = json.loads(subprocess.check_output(command, cwd=ROOT, text=True, timeout=65))
    faulted = report["faulted"]
    drops = sum(entry.get("drops", 0) for entry in report["qdisc_after"]) - sum(
        entry.get("drops", 0) for entry in report["qdisc_before"])
    assert drops > 0 and faulted["status"] == 504
    return {"case": "7", "http": {"status": faulted["status"], "elapsed_ms": faulted["elapsed_ms"]},
            "trace": selected_spans(trace, faulted["trace_id"]), "network": {"drops": drops}}

def scenario(binary, root, upstream, unreachable, include_network=False):
    cases = [("pressure", "gateway"), ("healthy", "none"), ("transport", "documents"),
             ("gateway_response", "gateway"), ("policy", "gateway"), ("upstream_http", "documents")]
    observations, answers = [], []
    for index, (kind, location) in enumerate(cases, 1):
        identifier = str(index)
        result = run_case(binary, root, identifier, kind, unreachable if kind == "transport" else upstream)
        observations.append(result)
        answers.append({"case": identifier, "type": kind, "location": location})
    if include_network:
        observations.append(network_observation(binary, root))
        answers.append({"case": "7", "type": "link_loss", "location": "documents"})
    observed = root / "observed.json"
    observed.write_text(json.dumps(observations), encoding="utf-8")
    (root / "truth.json").write_text(json.dumps(answers), encoding="utf-8")
    reports = {}
    for level in ("O1", "O2", "O3"):
        output = subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
                                          str(observed), "--level", level], cwd=ROOT, text=True, timeout=5)
        predictions = json.loads(output)
        (root / f"predictions-{level}.json").write_text(json.dumps(predictions), encoding="utf-8")
        reports[level] = evaluate(predictions, answers)
    assert reports["O1"]["unlocalized_rate"] == 1.0, reports
    assert reports["O2"]["unlocalized_rate"] == (1 / 6 if include_network else 0.2), reports
    assert reports["O3"]["top1_location_accuracy"] == reports["O3"]["type_accuracy"] == 1.0, reports
    assert reports["O3"]["false_positive_rate"] == 0.0, reports
    (root / "report.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
    print(json.dumps(reports))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument("--network", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temporary, documents_server(HeldDocuments) as upstream, \
            closing(socket.socket()) as absent:
        absent.bind(("127.0.0.1", 0))
        root = args.output if args.output else Path(temporary)
        if args.output:
            root.mkdir()
        scenario(args.gateway, root, upstream, absent.getsockname()[1], args.network)
