"""Rank observed failure boundaries from a spool collector and optional local audit."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from tools.fault_diagnosis import observed_boundary_failure
from tools.trace_report import read_rows


FIELDS = {
    "mcp.upstream.name", "mcp.transport.result", "mcp.transport.submitted", "mcp.transport.response_headers",
    "mcp.transport.uploaded_bytes", "mcp.upstream.tool_error", "http.response.status_code",
    "mcp.security.decision", "mcp.security.reason",
}
EVENTS = {"mcp.gateway.receive", "mcp.upstream.request", "mcp.security.inspect"}


def collector_rows(batches):
    for batch in batches:
        if not batch.get("accepted"):
            continue
        for span in batch["spans"]:
            attrs = {}
            for attribute in span.get("attributes", []):
                key = attribute["key"]
                if key not in FIELDS:
                    continue
                value = attribute["value"]
                attrs[key] = (int(value["intValue"]) if "intValue" in value else
                              value.get("boolValue", value.get("stringValue")))
            yield {"event": span["name"], "trace_id": span["traceId"], "span_id": span["spanId"],
                   "parent_span_id": span.get("parentSpanId"), "failed": span["status"]["code"] == 2,
                   "attributes": attrs}


def candidates(rows):
    spans = {}
    conflicts = set()
    for row in rows:
        if row["event"] not in EVENTS:
            continue
        key = row["trace_id"], row["span_id"]
        signature = row["event"], row.get("parent_span_id"), row["failed"]
        entry = spans.setdefault(key, {"signature": signature, "attributes": {}})
        if entry["signature"] != signature:
            conflicts.add(key)
        for name, value in row["attributes"].items():
            if name in FIELDS and entry["attributes"].setdefault(name, value) != value:
                conflicts.add(key)

    requests = defaultdict(list)
    for key, entry in spans.items():
        event, parent, failed = entry["signature"]
        owner = key[1] if event == "mcp.gateway.receive" else parent
        requests[key[0], owner or key[1]].append((key, event, failed, entry["attributes"]))

    results = []
    for (trace_id, owner), evidence in sorted(requests.items()):
        root = next((row for row in evidence if row[1] == "mcp.gateway.receive"), None)
        gaps = set()
        if not root:
            gaps.add("gateway_terminal_missing")
        else:
            upstream_seen = any(row[1] == "mcp.upstream.request" and row[0] not in conflicts for row in evidence)
            if not upstream_seen and not root[2]:
                gaps.add("gateway_terminal_without_upstream")
        ranked = []
        for key, event, failed, attrs in evidence:
            if key in conflicts:
                gaps.add("conflicting_span")
                continue
            if not failed or event == "mcp.gateway.receive":
                continue
            boundary, phase, alternative = None, None, None
            name = attrs.get("mcp.upstream.name")
            if event == "mcp.security.inspect" and attrs.get("mcp.security.decision") == "DENY":
                name, phase = name or "gateway", "authorization"
                boundary = "authentication_denied" if attrs.get("mcp.security.reason") == "invalid_token" else "policy_denied"
            elif event == "mcp.upstream.request":
                transport = attrs.get("mcp.transport.result")
                submitted = attrs.get("mcp.transport.submitted")
                headers = attrs.get("mcp.transport.response_headers")
                status = attrs.get("http.response.status_code", 0)
                if transport == "dns_no_current_address" and submitted is False and headers is False:
                    boundary, phase, alternative = transport, "dns_admission", "resolver or routing policy unavailable"
                else:
                    boundary, phase, alternative = observed_boundary_failure({"transport_result": transport,
                        "submitted": submitted, "response_headers": headers, "status": status,
                        "uploaded_bytes": attrs.get("mcp.transport.uploaded_bytes", 0),
                        "tool_error": attrs.get("mcp.upstream.tool_error")})
            if boundary and name:
                ranked.append({"boundary": boundary, "phase": phase, "server": name, "supporting_span": key[1],
                               "evidence": "observed", "competing_explanation": alternative})
            else:
                gaps.add("failed_span_without_boundary_details")
                if name and event == "mcp.upstream.request":
                    ranked.append({"boundary": "upstream_failure", "server": name, "supporting_span": key[1],
                                   "evidence": "possible", "competing_explanation": "transport or application"})
        ranked.sort(key=lambda row: (row["evidence"] != "observed", row["server"], row["supporting_span"]))
        observed = [row for row in ranked if row["evidence"] == "observed"]
        status = "COMPOUND" if len(observed) > 1 else "LOCATED" if observed else "ABSTAIN"
        if not ranked and not gaps and root and not root[2]:
            status = "HEALTHY"
        results.append({"trace_id": trace_id, "request_span": owner, "status": status, "candidates": ranked,
                        "observation_gaps": sorted(gaps), "root_cause": None if status == "HEALTHY" else "unresolved"})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("collector", type=Path)
    parser.add_argument("--audit", type=Path, action="append", default=[])
    args = parser.parse_args()
    batches = json.loads(args.collector.read_text(encoding="utf-8"))
    print(json.dumps(candidates([*collector_rows(batches), *read_rows(args.audit)]), indent=2))


if __name__ == "__main__":
    main()
