"""Run a paired R0–R5 tool-discovery and read-only task pilot."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import statistics
import sys
from threading import Lock
import time

from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.v2_stream_experiment import ROOT, digest, tree_hash, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for


DOCS = "documents__search"
OPS = "operations__add"
VARIANTS = ("healthy", "catalog_once", "catalog_down", "tool_once", "tool_down", "tool_slow")
SEED = 73021
GROUPS = {
    "R0": {},
    "R1": {},
    "R2": {"MCPGUARD_CATALOG_RETRIES": "2"},
    "R3": {"MCPGUARD_CATALOG_RETRIES": "2", "MCPGUARD_CIRCUIT_FAILURES": "2",
           "MCPGUARD_CIRCUIT_OPEN_MS": "140"},
    "R4": {"MCPGUARD_CATALOG_RETRIES": "2", "MCPGUARD_CIRCUIT_FAILURES": "2",
           "MCPGUARD_CIRCUIT_OPEN_MS": "140", "MCPGUARD_DOCUMENTS_ACTIVE": "2",
           "MCPGUARD_OPERATIONS_ACTIVE": "4", "MCPGUARD_MAX_QUEUE": "8",
           "MCPGUARD_QUEUE_MS": "450", "MCPGUARD_DEADLINE_MS": "550"},
}
GROUPS["R5"] = GROUPS["R4"].copy()
MAX_TASK_SECONDS = 1.4


class ArrivalLog:
    def __init__(self):
        self.lock = Lock()
        self.attempts = Counter()
        self.rows = []

    def write(self, server, rpc, outcome):
        case = str(rpc["id"]).split("-")[0]
        key = (server, case, rpc["method"])
        with self.lock:
            self.attempts[key] += 1
            sequence = self.attempts[key]
            marker = outcome(sequence) if callable(outcome) else outcome
            self.rows.append({"server": server, "request": rpc["id"], "case": case,
                              "method": rpc["method"], "occurrence": sequence,
                              "effect": marker, "ingress_monotonic_ns": time.monotonic_ns()})
        return marker


def fixtures(plan, arrivals):
    class Documents(DocumentsHandler):
        def do_POST(self):
            rpc = self.read_mcp_request()
            if rpc is None:
                return
            case = plan[str(rpc["id"]).split("-")[0]]
            method = rpc["method"]

            def effect(occurrence):
                if method == "tools/list" and (case == "catalog_down" or case == "catalog_once" and occurrence == 1):
                    return "actual_http_503"
                if method == "tools/call" and (case == "tool_down" or case == "tool_once" and occurrence == 1):
                    return "actual_http_503"
                return "upstream_delay" if method == "tools/call" and case == "tool_slow" else "none"

            marker = arrivals.write("documents", rpc, effect)
            if marker == "actual_http_503":
                self.reply(rpc["id"], error={"code": -32603, "message": "Fixture unavailable"}, status=503)
                return
            if marker == "upstream_delay":
                time.sleep(0.65)
            if method == "tools/list":
                self.reply(rpc["id"], result={"tools": [{"name": "search", "description": "Read fixture",
                    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                                    "required": ["query"], "additionalProperties": False}}]})
            elif method == "tools/call":
                try:
                    self.reply(rpc["id"], result={"content": [], "structuredContent": {"hits": [{"id": "DOC-001"}]}})
                except (BrokenPipeError, ConnectionResetError):
                    pass

    class Operations(OperationsHandler):
        def fixture_reply(self, request_id, method, params):
            arrivals.write("operations", {"id": request_id, "method": method}, "none")
            super().fixture_reply(request_id, method, params)

    return Documents, Operations


def run_task(port, case, variant, fallback):
    started = time.monotonic()
    deadline = started + MAX_TASK_SECONDS
    requests = []

    def call(method, suffix, **params):
        left = deadline - time.monotonic()
        identity = f"{case}-{suffix}"
        if left <= 0:
            return 0, {}
        try:
            status, body = exchange(port, message(method, identity, **params),
                                    timeout=left, deadline=deadline)
        except (OSError, ValueError):
            status, body = 0, {}
        wire = body if isinstance(body, dict) and body.get("id") == identity else {}
        requests.append({"case": case, "request": identity, "method": method,
                         "tool": params.get("name", ""), "status": status, "valid": bool(wire)})
        return status, wire.get("result", {})

    _, catalog = call("tools/list", "catalog")
    available = DOCS in {item["name"] for item in catalog.get("tools", [])}
    document = False
    if available:
        for attempt in range(1, 3 if fallback else 2):
            status, result = call("tools/call", f"document-{attempt}", name=DOCS, arguments={"query": "doc"})
            if status == 200 and result.get("structuredContent", {}).get("hits") == [{"id": "DOC-001"}]:
                document = True
                break
            if status not in (502, 503, 504):
                break
    status, result = call("tools/call", "arithmetic", name=OPS, arguments={"left": 7, "right": 8})
    arithmetic = status == 200 and result.get("structuredContent", {}).get("total") == 15
    elapsed = time.monotonic() - started
    outcome = "complete" if document and arithmetic else "degraded" if fallback and arithmetic else "failed"
    return {"case": case, "variant": variant, "outcome": outcome, "document": document,
            "arithmetic": arithmetic, "elapsed_ms": elapsed * 1000,
            "met_deadline": elapsed <= MAX_TASK_SECONDS, "gateway_calls": len(requests)}, requests


def one_group(binary, group, repeat, variants, order, *, circuit_settings=None):
    arrivals = ArrivalLog()
    plan = {case: variant if group != "R0" else "healthy" for case, variant in variants.items()}
    docs, ops = fixtures(plan, arrivals)
    settings = {**GROUPS[group], "MCPGUARD_MAX_ACTIVE": "8"}
    if circuit_settings is not None:
        settings.update(circuit_settings)
    env = {**env_for("", "off"), **settings}
    tasks, logical = [], []
    with documents_server(docs) as documents_port, documents_server(ops) as operations_port, \
            gateway_process(str(binary), documents_port, operations_port, env=env) as port, \
            ThreadPoolExecutor(max_workers=4) as jobs:
        for task, requests in jobs.map(lambda case: run_task(port, case, variants[case], group == "R5"), order):
            tasks.append(task)
            logical.extend(requests)
    tags = {"group": group, "repeat": repeat}
    network = arrivals.rows
    weights = sum(2 if row["method"] == "tools/list" else 1 for row in logical)
    extra_catalog = sum(max(0, count - 1) for (server, _, method), count in arrivals.attempts.items()
                        if server == "documents" and method == "tools/list")
    completed = sum(task["outcome"] == "complete" for task in tasks)
    degraded = sum(task["outcome"] == "degraded" for task in tasks)
    report = {**tags, "tasks": len(tasks), "complete": completed, "degraded": degraded,
              "failed": len(tasks) - completed - degraded, "deadline_met": sum(task["met_deadline"] for task in tasks),
              "gateway_calls": len(logical), "upstream_arrivals": len(network), "nominal_fanout": weights,
              "arrival_to_nominal_ratio": len(network) / weights,
              "extra_documents_catalog_arrivals": extra_catalog,
              "operations_completed": sum(task["arithmetic"] for task in tasks)}
    assert all(count <= 3 for (server, _, method), count in arrivals.attempts.items()
               if server == "documents" and method == "tools/list"), arrivals.attempts
    assert all(count == 1 for count in Counter(row["request"] for row in network
               if row["method"] == "tools/call").values())
    if group == "R0":
        assert completed == len(tasks), tasks
    return [[{**tags, **row} for row in table] for table in (tasks, logical, network)] + [report]


def run(binary, output):
    output.mkdir()
    variants = {f"t{i}": VARIANTS[i % len(VARIANTS)] for i in range(12)}
    runs, tasks, logical, network, schedules = [], [], [], [], []
    groups = list(GROUPS)
    for repeat in range(3):
        order = list(variants)
        random.Random(SEED + repeat).shuffle(order)
        sequence = groups[2 * repeat:] + groups[:2 * repeat]
        schedules.append({"repeat": repeat, "tasks": order, "groups": sequence})
        for group in sequence:
            a, b, c, summary = one_group(binary, group, repeat, variants, order)
            tasks.extend(a)
            logical.extend(b)
            network.extend(c)
            runs.append(summary)
    outputs = {"resilience_v2.csv": tasks, "logical_calls.csv": logical,
               "upstream_arrivals.csv": network, "resilience_runs.csv": runs}
    for filename, rows in outputs.items():
        write_csv(output / filename, rows)
    summary = {}
    for group in groups:
        subset = [item for item in runs if item["group"] == group]
        n = sum(item["tasks"] for item in subset)
        summary[group] = {"tasks": n, **{key: sum(item[key] for item in subset)
                         for key in ("complete", "degraded", "failed", "deadline_met", "operations_completed")},
                          "mean_arrival_to_nominal_ratio": statistics.mean(item["arrival_to_nominal_ratio"]
                                                                          for item in subset)}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    manifest = {"study": "local resilience pilot", "binary_sha256": digest(binary),
                "tree_sha256": tree_hash(), "experiment_sha256": digest(Path(__file__)),
                "seed": SEED, "variant_by_task": variants, "schedule": schedules,
                "settings": GROUPS, "agent_fallback_group": "R5", "task_budget_seconds": MAX_TASK_SECONDS,
                "network_aggregation": "nominal fanout counts a tools/list as two branches and each tool call as one",
                "data_sha256": {name: digest(output / name) for name in [*outputs, "summary.json"]}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    options = cli.parse_args()
    print(json.dumps(run(options.gateway.resolve(strict=True), options.output)))
