"""Infer a local fault location from allow-listed observations without experiment labels."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import time


EXPERIMENT_STAGES = {"pre_request", "upstream_connect", "response_headers"}


def applied_fault_stages(paths, trace_ids):
    requests, applied = defaultdict(list), defaultdict(list)
    for path in paths:
        with path.open(encoding="utf-8") as source:
            for line in source:
                row = json.loads(line)
                trace_id = row.get("trace_id")
                if trace_id not in trace_ids:
                    continue
                fields = row.get("attributes", {})
                if row.get("event") == "mcp.gateway.receive" and len(requests[trace_id]) < 2:
                    requests[trace_id].append((row.get("span_id"), fields.get("http.response.status_code")))
                if (row.get("event") == "mcp.fault.evaluate" and fields.get("fault.outcome") == "applied"
                        and len(applied[trace_id]) < 2):
                    applied[trace_id].append((row.get("parent_span_id"), fields.get("fault.value"),
                                              fields.get("fault.injection_point")))
    stages = {}
    for trace_id, events in applied.items():
        request = requests[trace_id]
        if len(events) != 1 or len(request) != 1:
            continue
        parent, status, stage = events[0]
        if parent and request[0] == (parent, status) and status in (500, 502, 503) and stage in EXPERIMENT_STAGES:
            stages[trace_id] = (status, stage)
    return stages


def diagnose(observation, level, applied_stage=None):
    if level in ("O3-v2", "O3-v3"):
        result = diagnose_transport(observation)
        network = observation.get("network", {})
        if (level == "O3-v3" and result[0] == "transfer_timeout" and
                network.get("exclusive_window") is True and network.get("drops", 0) > 0):
            return "path_loss_observed", "upstream_path"
        return result
    status = observation["http"]["status"]
    if 200 <= status < 300:
        return "healthy", "none"
    if level == "O1":
        return "unknown", "unknown"
    if level == "O4":
        if applied_stage and applied_stage[0] == status:
            return applied_stage[1], "gateway"
        level = "O3"
    trace = observation.get("trace", {})
    if trace.get("policy_denied"):
        return "policy", "gateway"
    if level == "O3":
        counters = observation.get("metrics", {})
        if counters.get("admission_rejections", 0):
            return "pressure", "gateway"
        if counters.get("gateway_deadlines", 0):
            return "deadline", "gateway"
    upstream = trace.get("upstream", [])
    failures = [entry for entry in upstream if entry.get("failed")]
    if len(failures) == 1:
        entry = failures[0]
        server = entry.get("server") or "unknown"
        if entry.get("status", 0) >= 500:
            return "upstream_http", server
        if not entry.get("status"):
            if level == "O3" and observation.get("network", {}).get("drops", 0):
                return "link_loss", server
            return "transport", server
    if upstream and not failures and all(200 <= entry.get("status", 0) < 300 for entry in upstream):
        return "gateway_response", "gateway"
    return "unknown", "unknown"


def diagnose_transport(observation):
    """Locate an observed lifecycle break while leaving its underlying cause open."""
    status = observation["http"]["status"]
    trace = observation.get("trace", {})
    upstream = trace.get("upstream", [])
    failures = [entry for entry in upstream if entry.get("failed")]
    if len(failures) > 1:
        return "unknown", "unknown"
    if len(failures) == 1:
        kind, _ = observed_branch_failure(failures[0])
        return (kind, failures[0].get("server") or "unknown") if kind else ("unknown", "unknown")
    if trace.get("policy_denied"):
        return "policy", "gateway"
    if 200 <= status < 300 and any(entry.get("transport_result") == "ok" and
                                   entry.get("response_headers") is True for entry in upstream):
        return "healthy", "none"
    counters = observation.get("metrics", {})
    if counters.get("admission_rejections", 0) and not upstream:
        return "pressure", "gateway"
    return "unknown", "unknown"


def observed_branch_failure(entry):
    phase = entry.get("transport_result")
    headers = entry.get("response_headers") is True
    if entry.get("tool_error") and phase == "ok" and 200 <= entry.get("status", 0) < 300:
        return "tool_error", "application"
    if phase == "connect_failed" and entry.get("submitted") is True and not headers:
        return "connect_failure", "connect"
    if phase == "timeout" and entry.get("submitted") is True:
        return "transfer_timeout", "response_body" if headers else "transfer"
    if phase in ("partial_response", "receive_failed") and headers:
        return "response_interrupted", "response_body"
    if phase == "peer_closed" and not headers and entry.get("uploaded_bytes", 0) > 0:
        return "response_missing", "response_headers"
    if phase == "ok" and headers and entry.get("status", 0) >= 500:
        return "upstream_http", "application"
    return None, None


def observed_boundary_failure(entry):
    transport = entry.get("transport_result")
    if entry.get("submitted") is True and entry.get("response_headers") is False and entry.get("status", 0) == 0:
        if transport == "tls_verification_failed":
            return transport, "tls_verification", "certificate identity, validity or trust failure is unresolved"
        if transport == "tls_handshake_failed":
            return transport, "tls_handshake", "peer behavior or TLS negotiation failure is unresolved"
        if transport == "tls_ca_invalid":
            return transport, "tls_configuration", "configured trust material could not be used"
    kind, phase = observed_branch_failure(entry)
    explanation = ("peer stall or impairment on the path" if kind == "transfer_timeout" else
                   "failure origin beyond the observed upstream boundary is unresolved")
    return kind, phase, explanation


def diagnose_joint(observation):
    trace = observation.get("trace", {})
    requests = trace.get("requests", [])
    candidates, effects = {}, []
    incomplete = not requests or trace.get("missing_parent", 0) > 0
    partial = False
    healthy_requests = 0

    def candidate(server, operation, kind, phase, evidence, explanation):
        key = server, operation, kind
        row = candidates.setdefault(key, {"affected_server": server, "affected_operation": operation,
            "observed_failure_type": kind, "failure_phase": phase, "supporting_evidence": [],
            "competing_explanation": explanation, "root_cause": "unresolved"})
        row["supporting_evidence"].append(evidence)

    for request in requests:
        branches = request["branches"]
        failures = [entry for entry in branches if entry.get("failed")]
        for entry in failures:
            kind, phase, explanation = observed_boundary_failure(entry)
            if kind and entry.get("server"):
                candidate(entry["server"], entry["operation"], kind, phase,
                          {"upstream_span": entry["span"], "parent_request": request["span"],
                           "transport_result": entry["transport_result"], "upstream_http_status": entry["status"]}, explanation)
            else:
                incomplete = True
        if request.get("policy_denied"):
            candidate("gateway", request["operation"], "policy", "authorization", {"request": request["span"]},
                      "specific enforcement reason is outside this projection")
        stable = 200 <= request["status"] < 300 and not request["failed"]
        if failures and request["operation"] == "tools/list" and stable and any(not entry["failed"] for entry in branches):
            partial = True
            effects.append({"request": request["span"], "outcome": "partial_catalog"})
        elif failures and (not stable or request["failed"]):
            effects.append({"request": request["span"], "outcome": "affected_gateway_response"})
        elif stable and branches:
            healthy_requests += 1
        elif not request.get("policy_denied"):
            incomplete = True

    for response in observation.get("http", {}).get("responses", []):
        if response["status"] == 503 and response.get("reason") in {"gateway_global_limit", "gateway_queue_full", "gateway_upstream_limit"}:
            candidate("gateway", response["operation"], "pressure", "admission",
                      {"http_status": response["status"], "gateway_reason": response["reason"]},
                      "the admitted workload and its underlying cause are outside this response")
    observations = list(candidates.values())
    for row in observations:
        row["diagnosis_status"] = "concurrent_observed" if len(observations) > 1 else "primary_observed_boundary"
    if observations:
        status = "COMPOUND" if len(observations) > 1 else "PARTIAL_SERVICE" if partial else "LOCATED"
    else:
        status = "HEALTHY" if healthy_requests and not incomplete else "ABSTAIN"
    return {"diagnosis_status": status, "candidates": observations, "effects": effects,
            "observation_incomplete": incomplete, "root_cause": "unresolved" if status != "HEALTHY" else None}


def diagnose_with_wire_parent(observation):
    from servers.telemetry import parse

    scope = observation.get("trace", {})
    requests = list(scope.get("requests", []))
    known = {row["span"] for row in requests}
    anchors = {}
    for response in observation.get("http", {}).get("responses", []):
        carrier = parse(response.get("traceparent"))
        status, operation = response.get("status"), response.get("operation")
        if (not carrier or carrier[0] != observation["case"] or not carrier[2] or carrier[1] in known or
                type(status) is not int or not 100 <= status <= 599 or not isinstance(operation, str)):
            continue
        parent = carrier[1]
        anchors[parent] = {"span": parent, "status": status, "operation": operation, "failed": status >= 400,
                           "branches": []} if parent not in anchors else None
    for orphan in scope.get("orphans", []):
        anchor = anchors.get(orphan.get("parent"))
        if anchor and orphan["operation"] == anchor["operation"] and orphan.get("server"):
            anchor["branches"].append(orphan)
    restored = {key: anchor for key, anchor in anchors.items() if anchor and anchor["branches"]}
    owned_requests = requests + list(restored.values())
    sockets = {branch["span"]: branch["socket"] for request in owned_requests for branch in request["branches"]
               if "socket" in branch}
    result = diagnose_joint({**observation, "trace": {**scope, "requests": owned_requests}})
    for candidate in result["candidates"]:
        for evidence in candidate["supporting_evidence"]:
            if evidence.get("parent_request") in restored:
                evidence["parent_source"] = "correlated_gateway_http_response"
            if evidence.get("upstream_span") in sockets:
                evidence["socket_context"] = {"scope": "connection_cumulative", **sockets[evidence["upstream_span"]]}
    result["wire_matched_parents"] = len(restored)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--level", choices=("O1", "O2", "O3", "O3-v2", "O3-v3", "O4", "O5", "O6"), required=True)
    parser.add_argument("--gateway-trace", action="append", type=Path, default=[])
    args = parser.parse_args()
    if bool(args.gateway_trace) != (args.level == "O4"):
        parser.error("--gateway-trace requires O4 and O4 requires trusted local gateway traces")
    profiles = json.loads(args.observations.read_text(encoding="utf-8"))
    stages = applied_fault_stages(args.gateway_trace, {item["case"] for item in profiles}) if args.gateway_trace else {}
    results = []
    for item in profiles:
        started = time.perf_counter_ns()
        if args.level == "O6":
            result = diagnose_with_wire_parent(item)
        elif args.level == "O5":
            result = diagnose_joint(item)
        else:
            kind, location = diagnose(item, args.level, stages.get(item["case"]))
            result = {"type": kind, "location": location}
        results.append({"case": item["case"], **result, "diagnostic_us": (time.perf_counter_ns() - started) / 1000})
    print(json.dumps(results))


if __name__ == "__main__":
    main()
