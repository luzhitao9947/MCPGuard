"""Record redacted diagnostic plans and replay them only through the local MCP gateway."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import time

from agents.deterministic import exchange, message
from agents.diagnosis_workflow import STEPS


def record(report):
    if "replay_plan" in report:
        return report["replay_plan"]
    steps = [{"step": step, "attempt": attempt["attempt"], "sequence": attempt["sequence"]}
             for step, data in report["steps"].items() for attempt in data["attempts"]]
    return {"schema": 1, "task_id": report["task_id"], "node": report["node"],
            "operations": sorted(steps, key=lambda item: item["sequence"])}


def validate(plan):
    if not isinstance(plan, dict) or set(plan) != {"schema", "task_id", "node", "operations"}:
        raise ValueError("Invalid replay envelope")
    if type(plan["schema"]) is not int or plan["schema"] != 1:
        raise ValueError("Invalid replay schema")
    for key, pattern in (("task_id", r"[A-Za-z0-9_.-]{1,48}"), ("node", r"[A-Za-z0-9_]{1,48}")):
        if not isinstance(plan[key], str) or not re.fullmatch(pattern, plan[key]):
            raise ValueError("Invalid replay identifier")
    operations = plan["operations"]
    if not isinstance(operations, list) or not 1 <= len(operations) <= 5:
        raise ValueError("Invalid replay length")
    seen = {}
    for sequence, item in enumerate(operations, 1):
        if not isinstance(item, dict) or set(item) != {"step", "attempt", "sequence"}:
            raise ValueError("Invalid replay entry")
        step = item["step"]
        if not isinstance(step, str) or step not in STEPS or type(item["attempt"]) is not int or \
                type(item["sequence"]) is not int or item["sequence"] != sequence or \
                item["attempt"] != seen.get(step, 0) + 1 or item["attempt"] > 3:
            raise ValueError("Invalid replay step or order")
        if step == "active" and not {"logs", "metrics"} <= seen.keys():
            raise ValueError("Replay step dependencies missing")
        seen[step] = item["attempt"]


def replay(port, plan, *, timeout=4.0, token=None):
    validate(plan)
    if not 0 < timeout <= 30:
        raise ValueError("Invalid replay deadline")
    deadline = time.monotonic() + timeout
    auth = {"Authorization": "Bearer " + token} if token else None
    results = []
    for entry in plan["operations"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        step = entry["step"]
        identity = f'replay-{entry["sequence"]}'
        request = message("tools/call", identity, name=STEPS[step], arguments={"node": plan["node"]})
        request["params"]["_meta"]["mcpguard.experiment"] = {
            "experimentId": "network_diagnosis", "logicalTaskId": plan["task_id"],
            "logicalOperationId": step, "workflowStepId": step, "attemptId": str(entry["attempt"])}
        reason = "transport"
        status = None
        try:
            status, payload = exchange(port, request, auth, timeout=remaining, deadline=deadline)
            reason = "received" if isinstance(payload, dict) and payload.get("id") == identity else "invalid_response"
        except (OSError, http.client.HTTPException, ValueError):
            pass
        results.append({**entry, "status": status, "outcome": reason})
    return {"operations": results, "remaining": len(plan["operations"]) - len(results)}


def read(path, limit=8192):
    with path.open("rb") as source:
        payload = source.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Replay input too large")
    return json.loads(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    capture = modes.add_parser("record")
    capture.add_argument("report", type=Path)
    capture.add_argument("plan", type=Path)
    play = modes.add_parser("run")
    play.add_argument("port", type=int)
    play.add_argument("plan", type=Path)
    play.add_argument("--timeout", type=float, default=4.0)
    args = parser.parse_args()
    if args.mode == "record":
        plan = record(read(args.report, 96 * 1024))
        validate(plan)
        with args.plan.open("x", encoding="utf-8") as destination:
            json.dump(plan, destination, indent=2)
    else:
        print(json.dumps(replay(args.port, read(args.plan), timeout=args.timeout,
                                token=os.environ.get("MCPGUARD_TOKEN")), indent=2))


if __name__ == "__main__":
    main()
