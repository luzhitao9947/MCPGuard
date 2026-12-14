"""Deterministic two-step MCP task for the local read-only fixtures."""
import argparse
import http.client
import json
import os
import time

from agents.deterministic import exchange, message
from servers.telemetry import span


TRANSIENT_HTTP = {500, 502, 503, 504}
STEP_TOOLS = {"lookup": "documents__search", "compute": "operations__add"}


def structured_reply(status, wire, request_id):
    if status in TRANSIENT_HTTP:
        return None, "server_error", True
    if status != 200:
        return None, "http_rejected", False
    response = wire
    if isinstance(response, bytes):
        # The gateway emits each complete SSE JSON document on one data line.
        events = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")]
        response = events[-1] if events else None
    if not isinstance(response, dict) or response.get("id") != request_id:
        return None, "invalid_response", False
    result = response.get("result")
    if (not isinstance(result, dict) or result.get("resultType") != "complete"
            or result.get("isError") is True):
        return None, "mcp_failure", False
    value = result.get("structuredContent")
    if not isinstance(value, dict):
        return None, "invalid_response", False
    return value, "ok", False


def run_task(port, *, recovery=False, token=None, task_id="task", timeout=6):
    """Retry only the fixed read-only fixtures, once per step, on transport faults."""
    with span("mcp.agent.workflow") as workflow:
        result = _run_task(port, recovery, token, task_id, timeout, workflow)
        if workflow:
            workflow.attributes["workflow.outcome"] = result["outcome"]
            workflow.failed = result["outcome"] == "failed"
        return result


def _run_task(port, recovery, token, task_id, timeout, workflow):
    attempts = []
    step_ids = {}
    last_attempt = {}
    parent = workflow.carrier() if workflow else None
    headers = {"Authorization": f"Bearer {token}"} if token else None

    def call(step, **arguments):
        attrs = {"workflow.step": step, "mcp.tool.name": STEP_TOOLS[step]}
        if step == "compute" and "lookup" in step_ids:
            attrs["workflow.depends_on_span_id"] = step_ids["lookup"]
        with span("mcp.agent.step", parent, **attrs) as trace_step:
            if trace_step:
                step_ids[step] = trace_step.span_id
            for attempt in range(1, 3 if recovery else 2):
                request_id = f"{task_id}-{step}-{attempt}"
                request = message("tools/call", request_id, name=STEP_TOOLS[step], arguments=arguments)
                start = time.monotonic_ns()
                status = None
                fields = {"mcp.method": "tools/call", "workflow.attempt": attempt}
                if step in last_attempt:
                    fields["workflow.retry_of_span_id"] = last_attempt[step]
                with span("mcp.agent.client", trace_step.carrier() if trace_step else None, **fields) as client:
                    try:
                        status, wire = exchange(port, request, headers, timeout=timeout, trace=client)
                        value, outcome, transient = structured_reply(status, wire, request_id)
                    except TimeoutError:
                        value, outcome, transient = None, "timeout", True
                    except (ConnectionError, http.client.HTTPException, json.JSONDecodeError):
                        value, outcome, transient = None, "transport_or_decode_failure", True
                    if client:
                        if step in last_attempt:
                            client.links.append({"trace_id": client.trace_id, "span_id": last_attempt[step]})
                        last_attempt[step] = client.span_id
                        client.attributes["workflow.outcome"] = outcome
                        if status is not None:
                            client.attributes["http.response.status_code"] = status
                        client.failed = value is None
                attempts.append({"step": step, "request_id": request_id, "attempt": attempt,
                                 "http_status": status, "outcome": outcome,
                                 "elapsed_us": (time.monotonic_ns() - start) // 1000})
                if value is not None or not transient:
                    if trace_step:
                        trace_step.failed = value is None
                    return value, outcome, transient
            if trace_step:
                trace_step.failed = value is None
            return value, outcome, transient
    lookup, outcome, _ = call("lookup", query="闸门")
    if lookup is None:
        return {"outcome": "failed", "reason": outcome, "attempts": attempts}
    hits = lookup.get("hits")
    if not isinstance(hits, list) or any(not isinstance(hit, dict) or
                                        not isinstance(hit.get("id"), str) for hit in hits):
        return {"outcome": "failed", "reason": "invalid_lookup_data", "attempts": attempts}
    expected = len(hits) + 2
    calculation, outcome, transient = call("compute", left=len(hits), right=2)
    if calculation is None:
        if recovery and transient:
            attrs = {"workflow.outcome": "degraded"}
            if "compute" in last_attempt:
                attrs["workflow.fallback_of_span_id"] = last_attempt["compute"]
            if "lookup" in step_ids:
                attrs["workflow.depends_on_span_id"] = step_ids["lookup"]
            with span("mcp.agent.fallback", parent, **attrs) as fallback:
                if fallback and "compute" in last_attempt:
                    fallback.links.append({"trace_id": fallback.trace_id, "span_id": last_attempt["compute"]})
                return {"outcome": "degraded", "total": expected, "attempts": attempts}
        return {"outcome": "failed", "reason": outcome, "attempts": attempts}
    total = calculation.get("total")
    if type(total) is not int or total != expected:
        return {"outcome": "failed", "reason": "invalid_calculation", "attempts": attempts}
    return {"outcome": "completed", "total": total, "attempts": attempts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--task-id", default="task")
    args = parser.parse_args()
    result = run_task(args.port, recovery=args.recover, task_id=args.task_id,
                      token=os.environ.get("MCPGUARD_TOKEN"))
    print(json.dumps(result, indent=2))
    raise SystemExit(result["outcome"] == "failed")
