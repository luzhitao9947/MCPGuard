"""Summarize observed associations between gateway failure and injected faults."""
import argparse
from collections import defaultdict
import json
from pathlib import Path


def summarize(rows):
    children = defaultdict(list)
    gateway = []
    for row in rows:
        if row["event"] == "mcp.gateway.receive":
            gateway.append(row)
        if "parent_span_id" in row:
            children[row["trace_id"], row["parent_span_id"]].append(row)
    calls = []
    for row in gateway:
        attrs = row["attributes"]
        if attrs.get("mcp.method") != "tools/call":
            continue
        branches = children[row["trace_id"], row["span_id"]]
        applied = [child for child in branches if child["event"] == "mcp.fault.evaluate" and
                   child["attributes"].get("fault.outcome") == "applied"]
        if not applied:
            continue
        calls.append({
            "trace_id": row["trace_id"],
            "gateway_span_id": row["span_id"],
            "fault_rules": [child["attributes"]["fault.rule_id"] for child in applied],
            "upstream": [
                {"method": child["attributes"].get("mcp.method"),
                 "status": child["attributes"].get("http.response.status_code"),
                 "failed": child["failed"]}
                for child in branches if child["event"] == "mcp.upstream.request"
            ],
            "downstream_status": attrs.get("http.response.status_code"),
            "downstream_failed": row["failed"],
            "agent_task_outcome": None,
        })
    injections = sum(len(call["fault_rules"]) for call in calls)
    failures = sum(call["downstream_failed"] for call in calls)
    return {
        "observed_injections": injections,
        "associated_failed_gateway_calls": failures,
        "observed_failure_amplification": failures / injections if injections else None,
        "calls": calls,
    }


def propagation_graph(rows):
    nodes = {(row["trace_id"], row["span_id"]): row for row in rows}
    edges = []
    unresolved = []

    def connect(source, target, relation):
        if source and target:
            edge = {"source": list(source), "target": list(target), "relation": relation}
            (edges if source in nodes and target in nodes else unresolved).append(edge)

    for identity, row in nodes.items():
        trace_id, _ = identity
        parent = (trace_id, row["parent_span_id"]) if row.get("parent_span_id") else None
        connect(parent, identity, "parent")
        attrs = row["attributes"]
        for field, relation in (("workflow.depends_on_span_id", "data_dependency"),
                                ("workflow.retry_of_span_id", "retry"),
                                ("workflow.fallback_of_span_id", "fallback")):
            if attrs.get(field):
                connect((trace_id, attrs[field]), identity, relation)
        for link in row.get("links", []):
            if link.get("trace_id") and link.get("span_id"):
                connect((link["trace_id"], link["span_id"]), identity, "span_link")
        if row["event"] == "mcp.fault.evaluate" and attrs.get("fault.outcome") == "applied":
            connect(identity, parent, "observed_fault_association")

    return {"nodes": [{"id": list(key), "event": row["event"], "failed": row["failed"]}
                      for key, row in nodes.items()],
            "edges": edges, "unresolved": unresolved}


def lifecycle_projection(rows, cases, *, retain_orphans=False):
    """Retain request-owned transport observations and omit all experiment attributes."""
    observed = {item["case"]: {**item, "trace": {"requests": [], "upstream": []}} for item in cases}
    receive = {}
    children = []
    for row in rows:
        case = row["trace_id"]
        if case not in observed:
            continue
        if row["event"] == "mcp.gateway.receive":
            a = row["attributes"]
            request = {"span": row["span_id"], "operation": a.get("mcp.tool.name") or a.get("mcp.method"),
                       "status": a.get("http.response.status_code", 0), "failed": row["failed"], "branches": []}
            receive[case, row["span_id"]] = request
            observed[case]["trace"]["requests"].append(request)
        elif row["event"] in ("mcp.upstream.request", "mcp.security.inspect"):
            children.append(row)
    for row in children:
        case = row["trace_id"]
        scope = observed[case]["trace"]
        request = receive.get((case, row.get("parent_span_id")))
        a = row["attributes"]
        if request is None:
            scope["missing_parent"] = scope.get("missing_parent", 0) + 1
            if not retain_orphans or row["event"] != "mcp.upstream.request":
                continue
        if row["event"] == "mcp.security.inspect":
            if a.get("mcp.security.decision") == "DENY":
                request["policy_denied"] = scope["policy_denied"] = True
            continue
        branch = {"span": row["span_id"], "server": a.get("mcp.upstream.name"),
                  "operation": a.get("mcp.tool.name") or a.get("mcp.method") or (request and request["operation"]),
                  "failed": row["failed"], "status": a.get("http.response.status_code", 0),
                  "transport_result": a.get("mcp.transport.result"), "submitted": a.get("mcp.transport.submitted"),
                  "response_headers": a.get("mcp.transport.response_headers"),
                  "uploaded_bytes": a.get("mcp.transport.uploaded_bytes", 0), "tool_error": a.get("mcp.upstream.tool_error")}
        tcp = (a.get("mcp.socket.rtt_us"), a.get("mcp.socket.retrans_total"))
        if retain_orphans and all(type(value) is int and value >= 0 for value in tcp):
            branch["socket"] = {"rtt_us": tcp[0], "retransmissions_cumulative": tcp[1]}
        if request is None:
            scope.setdefault("orphans", []).append({**branch, "parent": row.get("parent_span_id")})
        else:
            request["branches"].append(branch)
            scope["upstream"].append(branch)
    return list(observed.values())


def read_rows(paths):
    for path in paths:
        with path.open(encoding="utf-8") as audit:
            yield from (json.loads(line) for line in audit if line.strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path, nargs="+")
    parser.add_argument("--graph", action="store_true")
    args = parser.parse_args()
    report = propagation_graph if args.graph else summarize
    print(json.dumps(report(read_rows(args.audit)), indent=2))
