"""Deterministic read-only network diagnosis over the MCPGuard gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import re
from threading import Lock
import time

from agents.deterministic import exchange, message
from agents.recovery import structured_reply
from servers.telemetry import span


STEPS = {"logs": "logs__read", "metrics": "metrics__sample", "active": "diagnostics__probe"}
DAG = {"logs": [], "metrics": [], "active": ["logs", "metrics"]}


class Budget:
    def __init__(self, duration, retries):
        self.expires = time.monotonic() + duration
        self.retries = retries
        self.lock = Lock()
        self.submitted = 0

    def remaining(self):
        return self.expires - time.monotonic()

    def dispatch_order(self):
        with self.lock:
            self.submitted += 1
            return self.submitted

    def retry(self):
        with self.lock:
            if self.retries and self.remaining() > 0.01:
                self.retries -= 1
                return True
        return False


def workflow(port, node, *, timeout=3.0, retries=1, token=None, executor_token=None, task_id="diagnosis"):
    if not 0 < timeout <= 30 or not 0 <= retries <= 2:
        raise ValueError("Invalid workflow budget")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", task_id):
        raise ValueError("Invalid task ID")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,48}", node):
        raise ValueError("Invalid node ID")
    budget = Budget(timeout, retries)
    headers = {"Authorization": "Bearer " + token} if token else None
    executor_headers = {"Authorization": "Bearer " + executor_token} if executor_token is not None else headers
    with span("mcp.agent.workflow", **{"workflow.name": "network_diagnosis"}) as root:
        parent = root.carrier() if root else None

        def execute(step, dependencies=()):
            attrs = {"workflow.step": step, "mcp.tool.name": STEPS[step]}
            with span("mcp.agent.step", parent, **attrs) as frame:
                if frame:
                    frame.links.extend({"trace_id": frame.trace_id, "span_id": upstream}
                                       for upstream in dependencies if upstream)
                result = None
                attempts = []
                previous = None
                outcome = "deadline"
                while (remaining := budget.remaining()) > 0:
                    attempt = len(attempts) + 1
                    identity = f"{task_id}-{step}-{attempt}"
                    request = message("tools/call", identity, name=STEPS[step], arguments={"node": node})
                    request["params"]["_meta"]["mcpguard.experiment"] = {
                        "experimentId": "network_diagnosis", "logicalTaskId": task_id,
                        "logicalOperationId": step, "workflowStepId": step, "attemptId": str(attempt)}
                    current = {"mcp.method": "tools/call", "workflow.attempt": attempt}
                    if previous:
                        current["workflow.retry_of_span_id"] = previous
                    status = None
                    sequence = budget.dispatch_order()
                    with span("mcp.agent.client", frame.carrier() if frame else None, **current) as client:
                        try:
                            auth = executor_headers if step == "active" else headers
                            status, body = exchange(port, request, auth, timeout=remaining, trace=client,
                                                    deadline=budget.expires)
                            result, outcome, transient = structured_reply(status, body, identity)
                        except (OSError, http.client.HTTPException, json.JSONDecodeError):
                            result, outcome, transient = None, "transport", True
                        if client:
                            previous = client.span_id
                            client.failed = result is None
                            if status is not None:
                                client.attributes["http.response.status_code"] = status
                    attempts.append({"id": identity, "sequence": sequence, "attempt": attempt,
                                     "status": status, "outcome": outcome})
                    if result is not None or not transient or not budget.retry():
                        break
                if frame:
                    frame.failed = result is None
                return {"outcome": outcome, "attempts": attempts, "data": result}, frame.span_id if frame else None

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = {step: pool.submit(execute, step) for step in ("logs", "metrics")}
            first = {step: pending[step].result() for step in pending}
        active, _ = execute("active", tuple(first[step][1] for step in DAG["active"]))
        results = {**{step: result[0] for step, result in first.items()}, "active": active}
        reachability = active["data"].get("tcp_status") if active["data"] else "unknown"
        outcome = "complete" if all(item["data"] is not None for item in results.values()) else "degraded"
        if root:
            root.attributes["workflow.outcome"] = outcome
        return {"task_id": task_id, "node": node, "outcome": outcome, "tcp_status": reachability,
                "dependency_graph": DAG, "steps": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("node")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--task-id", default="diagnosis")
    args = parser.parse_args()
    print(json.dumps(workflow(args.port, args.node, timeout=args.timeout, retries=args.retries,
                              token=os.environ.get("MCPGUARD_TOKEN"), executor_token=os.environ.get("MCPGUARD_EXECUTOR_TOKEN"),
                              task_id=args.task_id), indent=2))


if __name__ == "__main__":
    main()
