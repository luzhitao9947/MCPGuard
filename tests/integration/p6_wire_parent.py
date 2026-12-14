"""Evaluate actual HTTP-parent evidence when gateway receive spans are absent."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection
import json
from pathlib import Path
import random
import subprocess
import sys
from uuid import uuid4

from h1_joint_diagnosis import Documents, Operations, Stimuli
from m1 import documents_server, gateway_process
from m4 import env_for
from agents.deterministic import VERSION, message
from servers.telemetry import parse
from tools.diagnosis_eval import evaluate_joint
from tools.trace_report import lifecycle_projection, read_rows
from tools.v2_stream_experiment import digest

SEED = 581349


def save(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        file.write("\n")


def rpc(port, identity, trace_id, target):
    tool = {"documents": "documents__search", "operations": "operations__add"}.get(target)
    arguments = {"query": "闸门"} if target == "documents" else {"left": 4, "right": 7}
    request = message("tools/call", identity, name=tool, arguments=arguments) if tool else message("tools/list", identity)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": request["method"],
               "traceparent": f"00-{trace_id}-1234567890abcdef-01"}
    if tool:
        headers["Mcp-Name"] = tool
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as http:
        http.request("POST", "/mcp", json.dumps(request), headers)
        response = http.getresponse()
        carrier = response.getheader("traceparent")
        assert parse(carrier) and parse(carrier)[0] == trace_id
        response.read()
        return {"status": response.status, "operation": tool or request["method"],
                "traceparent": carrier, "reason": response.getheader("Mcpguard-Reason")}


def capture(binary, output, tcp_info):
    audit = output / "gateway.jsonl"
    conditions = [("documents", "http", [("documents", "upstream_http")])] * 4
    conditions += [("operations", "tool", [("operations", "tool_error")])] * 4
    conditions += [("list", "http", [("documents", "upstream_http"), ("operations", "upstream_http")])] * 4
    conditions += [(target, "slow", []) for target in ("documents", "operations") for _ in range(3)]
    random.Random(SEED).shuffle(conditions)
    observed, labels = [], []
    with ExitStack() as stack:
        class PersistentDocuments(Documents):
            protocol_version = "HTTP/1.1"
        class PersistentOperations(Operations):
            protocol_version = "HTTP/1.1"
        left = stack.enter_context(documents_server(PersistentDocuments if tcp_info else Documents))
        right = stack.enter_context(documents_server(PersistentOperations if tcp_info else Operations))
        env = {**env_for("", "off"), "MCPGUARD_TRACE_LOG": str(audit)}
        if tcp_info:
            env["MCPGUARD_UPSTREAM_TCP_INFO"] = "on"
        gateway = stack.enter_context(gateway_process(str(binary), left, right, env=env))
        for target, mode, expected in conditions:
            identity, trace_id = uuid4().hex, uuid4().hex
            engines = ("documents", "operations") if target == "list" else (target,)
            for engine in engines:
                Stimuli.modes[engine, identity] = mode
            response = rpc(gateway, identity, trace_id, target)
            observed.append({"case": trace_id, "http": {"responses": [response]}})
            labels.append({"case": trace_id, "labels": expected, "fixture": (target, mode)})
    return list(read_rows([audit])), observed, labels


def compare(output, rows, cases, labels):
    reports = {}
    masks = {"full": (rows, cases),
             "missing_parent": ([r for r in rows if r["event"] != "mcp.gateway.receive"], cases),
             "http_only": ([], cases)}
    missing, _ = masks["missing_parent"]
    without_carrier = [{**case, "http": {"responses": [{**item, "traceparent": None}
                        for item in case["http"]["responses"]]}} for case in cases]
    masks["missing_parent_without_carrier"] = (missing, without_carrier)
    randomizer = random.Random(SEED + 1)
    masks["random_35_percent"] = ([row for row in rows if randomizer.random() >= 0.35], cases)
    for name, (retained, sources) in masks.items():
        projected = lifecycle_projection(retained, sources, retain_orphans=True)
        observation = output / (name + ".observed.json")
        save(observation, projected)
        reports[name] = {"retained_spans": len(retained)}
        for version in ("O5", "O6"):
            result = subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
                                              str(observation), "--level", version], text=True)
            predicted = json.loads(result)
            save(output / f"{name}.{version}.json", predicted)
            metric = evaluate_joint(predicted, labels)
            decided = 1 - metric["abstention_rate"]
            metric["selective_exact_accuracy"] = metric["exact_match"] / decided if decided else None
            reports[name][version] = metric
    assert reports["full"]["O5"]["recall"] == reports["full"]["O6"]["recall"] == 1
    assert reports["missing_parent"]["O5"]["recall"] == 0 and reports["missing_parent"]["O6"]["recall"] == 1
    assert reports["missing_parent"]["O6"]["healthy_false_positive_rate"] == 0
    assert reports["missing_parent_without_carrier"]["O6"]["abstention_rate"] == 1
    assert reports["http_only"]["O6"]["abstention_rate"] == 1
    return reports


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--tcp-info", action="store_true")
    args = cli.parse_args()
    args.output.mkdir()
    binary = args.gateway.resolve(strict=True)
    raw, observed, truth = capture(binary, args.output, args.tcp_info)
    save(args.output / "truth.json", truth)
    report = compare(args.output, raw, observed, truth)
    socket_samples = sum("mcp.socket.rtt_us" in entry["attributes"] for entry in raw)
    if args.tcp_info:
        assert socket_samples > 0
    save(args.output / "socket-samples.json", {"observed": socket_samples, "requested": args.tcp_info})
    save(args.output / "report.json", report)
    save(args.output / "manifest.json", {"gateway_sha256": digest(binary), "seed": SEED, "runner_sha256": digest(Path(__file__)),
        "source_sha256": {name: digest(Path("tools") / name) for name in ("fault_diagnosis.py", "trace_report.py", "diagnosis_eval.py")},
        "sha256": {p.name: digest(p) for p in sorted(args.output.iterdir()) if p.is_file()}})
    print({mode: (data["O5"]["recall"], data["O6"]["recall"], data["O6"]["abstention_rate"]) for mode, data in report.items()})
