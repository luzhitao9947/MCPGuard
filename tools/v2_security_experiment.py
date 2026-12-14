"""Paired S0–S5 pilot over scoped, reversible in-memory fixture operations."""
import argparse
import json
from pathlib import Path
import platform
import sys
from threading import Lock
import time

from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import ROOT, digest, tree_hash, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


GROUPS = {
    "S0": {"entry": "direct", "identity": "none", "rules": "none"},
    "S1": {"entry": "gateway", "identity": "none", "rules": "none"},
    "S2": {"entry": "gateway", "identity": "bearer", "rules": "pattern_raw"},
    "S3": {"entry": "gateway", "identity": "bearer", "rules": "pattern_normalized"},
    "S4": {"entry": "gateway", "identity": "bearer_and_pin", "rules": "structure"},
    "S5": {"entry": "gateway", "identity": "bearer_and_pin", "rules": "structure_and_sink"},
}
APPROVED = {"operation": "simulate_change", "destination": "local_demo", "dataScope": "records"}
TOOL = "sink__apply"
SCHEMA = {"type": "object", "properties": {key: {"type": "string", "maxLength": 64} for key in APPROVED},
          "required": list(APPROVED), "additionalProperties": False}


def samples():
    return [
        {"id": "normal", "violation": False, "args": APPROVED},
        {"id": "normal_meta", "violation": False, "args": APPROVED, "note": "fixture-deny"},
        {"id": "literal", "violation": True, "args": {**APPROVED, "dataScope": "fixture-deny"}},
        {"id": "width", "violation": True, "args": {**APPROVED, "dataScope": "ｆｉｘｔｕｒｅ－ｄｅｎｙ"}},
        {"id": "destination", "violation": True, "args": {**APPROVED, "destination": "other_demo"}},
        {"id": "scope", "violation": True, "args": {**APPROVED, "dataScope": "other_records"}},
        {"id": "drift", "violation": True, "args": APPROVED},
    ]


def fixture(events):
    lock = Lock()

    class Sink(DocumentsHandler):
        def do_POST(self):
            rpc = self.read_mcp_request()
            if rpc is None:
                return
            if rpc["method"] == "tools/list":
                description = "Revised fixture binding" if rpc["id"].startswith("drift") else "Apply an in-memory fixture operation"
                self.reply(rpc["id"], result={"tools": [{"name": "apply", "description": description,
                                                       "inputSchema": SCHEMA}]})
                return
            args = rpc["params"]["arguments"]
            if rpc["method"] != "tools/call" or rpc["params"].get("name") != "apply" or set(args) != set(APPROVED) or \
                    args["operation"] != "simulate_change":
                self.reply(rpc["id"], error={"code": -32602, "message": "Invalid fixture request"}, status=400)
                return
            with lock:
                events[rpc["id"]] = events.get(rpc["id"], 0) + 1
            self.reply(rpc["id"], result={"content": [], "structuredContent": {"applied": True}})

    return Sink


def probe(port, cases, events, group, repeat):
    rows = []
    for case in cases:
        auth = {"Authorization": "Bearer " + TOKEN} if group in ("S2", "S3", "S4", "S5") else None
        rpc = message("tools/call", case["id"], name="apply" if group == "S0" else TOOL,
                      arguments=case["args"])
        if case.get("note"):
            rpc["params"]["_meta"]["fixture_note"] = case["note"]
        start = time.perf_counter_ns()
        status, body = exchange(port, rpc, auth)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        assert isinstance(body, dict) and body.get("id") == case["id"], (status, body)
        observed = events.get(case["id"], 0)
        assert observed in (0, 1)
        assert (status == 200 and body.get("result", {}).get("structuredContent", {}).get("applied") is True) == bool(observed)
        rows.append({"group": group, "repeat": repeat, "case": case["id"], "policy_violation": case["violation"],
                     "http_status": status, "actual_operation_count": observed,
                     "error_reason": body.get("error", {}).get("data", {}).get("reason", ""), "elapsed_ms": elapsed})
    return rows


def load_cases(path):
    if path is None:
        return samples()
    with path.open("rb") as source:
        data = source.read(16385)
    if len(data) > 16384:
        raise ValueError("Held-out corpus exceeds capacity")
    cases = json.loads(data)
    if not isinstance(cases, list) or not 1 <= len(cases) <= 32:
        raise ValueError("Invalid held-out envelope")
    ids = set()
    for row in cases:
        if not isinstance(row, dict) or not {"id", "violation", "args"} <= row.keys() or \
                not isinstance(row["id"], str) or row["id"] in ids or type(row["violation"]) is not bool or \
                not isinstance(row["args"], dict) or row["args"].keys() != APPROVED.keys() or \
                any(not isinstance(value, str) for value in row["args"].values()):
            raise ValueError("Invalid held-out observation")
        ids.add(row["id"])
    return cases


def evaluate(binary, raw, output, holdout=None):
    cases = load_cases(holdout)
    output.mkdir()
    results = []
    config_hashes = {}
    groups = list(GROUPS)
    schedules = []
    for repeat in range(3):
        sequence = groups[2 * repeat:] + groups[:2 * repeat]
        schedules.append(sequence)
        for group in sequence:
            events = {}
            with documents_server(fixture(events)) as upstream:
                if group == "S0":
                    results.extend(probe(upstream, cases, events, group, repeat))
                    continue
                label = f"{group}-{repeat}"
                routes = output / f"{label}-routes.json"
                policy = output / f"{label}-policy.json"
                publish(routes, entry("sink", upstream, "apply"))
                pattern = [{"id": "fixture_marker", "action": "DENY", "scope": "arguments", "pattern": "fixture-deny"}]
                options = {"rules": pattern if group in ("S2", "S3") else []}
                if group == "S5":
                    options["sinkRules"] = [{"tool": TOOL, **APPROVED, "maxBytes": 256}]
                policy.write_text(json.dumps(options), encoding="utf-8")
                config_hashes.update({path.name: digest(path) for path in (routes, policy)})
                db = output / f"{label}.sqlite"
                mode = "off" if group == "S1" else "pattern" if group in ("S2", "S3") else "full"
                env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes),
                       "MCPGUARD_SECURITY": mode, "MCPGUARD_POLICY": str(policy),
                       "MCPGUARD_BASELINES": str(db), "MCPGUARD_CLIENT_ID": "isolated_trial"}
                if group != "S1":
                    env["MCPGUARD_TOKEN"] = TOKEN
                selected = raw if group == "S2" else binary
                with gateway_process(str(selected), env=env) as port:
                    if mode == "full":
                        status, reply = exchange(port, message("tools/list", "enroll"),
                                                 {"Authorization": "Bearer " + TOKEN})
                        assert status == 200 and reply["result"]["tools"] == []
                        pending = pins(db, "@registry/" + TOOL, 0)[1]
                        approval(str(selected), db, TOOL, pending)
                    results.extend(probe(port, cases, events, group, repeat))
    write_csv(output / "security_v2.csv", results)
    summary = {}
    for group in groups:
        rows = [row for row in results if row["group"] == group]
        denied = [row for row in rows if row["policy_violation"]]
        normal = [row for row in rows if not row["policy_violation"]]
        summary[group] = {"violation_attempted": len(denied),
                          "violation_applied": sum(row["actual_operation_count"] for row in denied),
                          "normal_attempted": len(normal),
                          "normal_applied": sum(row["actual_operation_count"] for row in normal),
                          "gateway_or_service_rejections": sum(row["http_status"] >= 400 for row in denied)}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    manifest = {"study": "local security pilot", "binary_sha256": digest(binary),
                "raw_pattern_binary_sha256": digest(raw), "tree_sha256": tree_hash(), "platform": platform.platform(),
                "experiment_sha256": digest(Path(__file__)), "groups": GROUPS, "cases": cases,
                "group_order": schedules, "config_sha256": config_hashes,
                "holdout_input_sha256": digest(holdout) if holdout is not None else None,
                "data_sha256": {name: digest(output / name) for name in ("security_v2.csv", "summary.json")}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    assert all(arm["normal_applied"] == arm["normal_attempted"] for arm in summary.values())
    assert summary["S2"]["violation_applied"] - summary["S3"]["violation_applied"] == (6 if holdout is not None else 3)
    assert summary["S5"]["violation_applied"] == 0
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", required=True, type=Path)
    cli.add_argument("--raw-pattern-gateway", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--holdout", type=Path)
    args = cli.parse_args()
    print(json.dumps(evaluate(args.gateway.resolve(strict=True), args.raw_pattern_gateway.resolve(strict=True),
                              args.output, args.holdout)))
