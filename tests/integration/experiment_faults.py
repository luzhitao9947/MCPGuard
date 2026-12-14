"""Paired runs of the existing Agent and C fault injection engine."""
from collections import Counter
from contextlib import ExitStack
import json
import re
import socket
import time

from m1 import gateway_process
from m4 import env_for
from agents.recovery import run_task

ARMS = ("no_fault", "fault_no_recovery", "fault_recovery")
SEED = 60841


def cases():
    def inject(name, events, *, timeout=6):
        rules = []
        for idx, (step, attempt, action, value, odds) in enumerate(events, 1):
            rule = {"id": f"{name}-{idx}", "requestId": f"{name}-{step}-{attempt}",
                    "direction": "response", "action": action, "probabilityBps": odds}
            if value is not None:
                rule["value"] = value
            rules.append(rule)
        return {"id": name, "timeout": timeout, "missing": None, "rules": rules}

    yield inject("lookup-delay-30", [("lookup", 1, "delay", 30, 10000)])
    yield inject("compute-delay-95", [("compute", 1, "delay", 95, 10000)])
    yield inject("compute-delay-220", [("compute", 1, "delay", 220, 10000)])
    for step in ("lookup", "compute"):
        for status in (500, 502, 503):
            yield inject(f"{step}-http-{status}", [(step, 1, "http", status, 10000)])
    for odds in (1000, 5000, 9000):
        for trial in range(4):
            # Independent request IDs provide four draws for each configured probability.
            yield inject(f"prob-{odds}-{trial}", [("compute", 1, "http", 503, odds)])
    for step in ("lookup", "compute"):
        yield inject(f"{step}-timeout", [(step, 1, "timeout", 900, 10000)], timeout=0.30)
        yield inject(f"{step}-drop", [(step, 1, "drop", None, 10000)])
        yield inject(f"{step}-json", [(step, 1, "bad_json", None, 10000)])
        yield inject(f"{step}-tool-error", [(step, 1, "tool_error", None, 10000)])
    yield inject("compute-repeat", [("compute", 1, "http", 502, 10000),
                                    ("compute", 2, "http", 503, 10000)])
    yield inject("joint-faults", [("lookup", 1, "http", 503, 10000),
                                 ("compute", 1, "drop", None, 10000)])
    for upstream in ("documents", "operations"):
        yield {"id": f"{upstream}-unavailable", "timeout": 6, "missing": upstream, "rules": []}


def run_group(binary, temp, docs, ops, group, arm, prefix):
    config = temp / f"{prefix}.json"
    log = temp / f"{prefix}.log"
    rules = [rule for case in group for rule in case["rules"]]
    config.write_text(json.dumps({"seed": SEED, "rules": rules}), encoding="utf-8")
    mode = "off" if arm == "no_fault" else "on"
    rows = []
    with ExitStack() as stack:
        capture = stack.enter_context(log.open("wb"))
        missing = group[0]["missing"] if mode == "on" else None
        if missing:
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            absent = sock.getsockname()[1]
            if missing == "documents":
                docs = absent
            else:
                ops = absent
        port = stack.enter_context(gateway_process(binary, docs, ops, env=env_for(config, mode),
                                                    stderr=capture))
        if mode == "on" and "fault=enabled " not in log.read_text(encoding="utf-8"):
            raise RuntimeError("Gateway did not load the fault configuration")
        offset = 0
        for case in group:
            start = time.monotonic_ns()
            measured = run_task(port, recovery=arm == "fault_recovery", task_id=case["id"],
                                timeout=case["timeout"])
            elapsed = (time.monotonic_ns() - start) // 1000
            log_bytes = log.read_bytes()
            hits = re.findall(rb"fault=hit rule=([a-zA-Z0-9_-]+) ", log_bytes[offset:])
            offset = len(log_bytes)
            attempts = measured.pop("attempts")
            retries = sum(a["attempt"] > 1 for a in attempts)
            rows.append({"scenario": case["id"], "arm": arm, **measured, "elapsed_us": elapsed,
                         "phase_attempts": len(attempts), "retries": retries, "seed": SEED,
                         "fault_hits": [hit.decode() for hit in hits], "attempts": attempts,
                         "unavailable_upstream": missing})
    return rows


def run(binary, temp, docs, ops, selection):
    # The C rule table is capped at 32. Keep unavailable target ports in separate groups.
    active = [case for case in selection if not case["missing"]]
    groups = [active[i:i + 12] for i in range(0, len(active), 12)]
    groups.extend([case] for case in selection if case["missing"])
    return [row for arm in ARMS for i, group in enumerate(groups)
            for row in run_group(binary, temp, docs, ops, group, arm, f"{arm}-{i}")]


def verify(selection, rows):
    indexed = {(r["scenario"], r["arm"]): r for r in rows}
    for case in selection:
        baseline, raw, recovery = [indexed[case["id"], arm] for arm in ARMS]
        assert baseline["outcome"] == "completed" and not baseline["fault_hits"], baseline
        if case["missing"]:
            assert raw["outcome"] == "failed" and recovery["outcome"] == (
                "degraded" if case["missing"] == "operations" else "failed")
        for row in (raw, recovery):
            attempts = {a["request_id"] for a in row["attempts"]}
            expected = {rule["id"] for rule in case["rules"]
                        if rule["probabilityBps"] == 10000 and rule["requestId"] in attempts}
            assert expected.issubset(row["fault_hits"]), (case, row)
        shared = {a["request_id"] for a in raw["attempts"]} & {a["request_id"] for a in recovery["attempts"]}
        shared_rules = {r["id"] for r in case["rules"] if r["requestId"] in shared}
        assert shared_rules & set(raw["fault_hits"]) == shared_rules & set(recovery["fault_hits"])
        if case["id"].endswith("-timeout"):
            assert any(a["outcome"] == "timeout" for a in raw["attempts"]), raw
        if case["id"] == "joint-faults":
            assert raw["outcome"] == "failed" and recovery["outcome"] == "completed"
            assert len(recovery["fault_hits"]) == 2
        if case["id"] == "compute-repeat":
            assert raw["outcome"] == "failed" and recovery["outcome"] == "degraded"


def summarize(rows, latency_stats):
    groups = {}
    for arm in ARMS:
        selected = [row for row in rows if row["arm"] == arm]
        counts = Counter(r["outcome"] for r in selected)
        groups[arm] = {
            "count": len(selected), "outcomes": dict(counts),
            "completion_rate": (counts["completed"] + counts["degraded"]) / len(selected),
            "retries": sum(r["retries"] for r in selected),
            "injections": sum(len(r["fault_hits"]) for r in selected),
            "latency_us": latency_stats([r["elapsed_us"] for r in selected]),
        }
    return groups
