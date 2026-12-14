"""Independently check MCP responses, request ownership and terminal resource evidence."""
import argparse
from collections import Counter, defaultdict
from hashlib import file_digest
import json
from pathlib import Path

if __package__:
    from .spool_accounting import reconcile
else:
    from spool_accounting import reconcile


ZERO_AT_DRAIN = (
    "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests", "mcpguard_proxy_request_contexts",
    "mcpguard_upstream_requests", "mcpguard_pin_worker_pending", "mcpguard_telemetry_queue_depth",
    "mcpguard_telemetry_spool_pending", "mcpguard_telemetry_spool_staging_bytes", "mcpguard_telemetry_spool_staging_spans",
    *(f'mcpguard_buffer_bytes{{kind="{key}"}}' for key in ("request", "upstream_body", "sse", "downstream")),
)
SEMANTIC_FILES = {"plan.json", "responses.json", "gateway.jsonl", "upstream.json", "terminal.json", "collector.json"}


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique_members(pairs):
    value = dict(pairs)
    check(len(value) == len(pairs), "duplicate JSON member")
    return value


def decode(text):
    def invalid_number(token):
        raise ValueError(f"invalid JSON number: {token}")
    return json.loads(text, object_pairs_hook=unique_members, parse_constant=invalid_number)


def require_result(reply, identity):
    check(isinstance(reply, dict) and reply.get("jsonrpc") == "2.0" and "error" not in reply
          and reply.get("id") == identity and type(reply["id"]) is type(identity), "invalid JSON-RPC envelope")
    result = reply.get("result")
    check(isinstance(result, dict) and result.get("resultType") == "complete"
          and result.get("isError", False) is False, "missing or unsuccessful MCP result")
    return result


def check_response(kind, identity, wire):
    check(wire["status"] == 200 and wire["protocol"] == "HTTP/1.1", "unexpected HTTP response")
    if kind in {"stream", "cancel"}:
        check(wire["media"] == "text/event-stream", "expected an SSE response")
        blocks = wire["body"].replace("\r\n", "\n").split("\n\n")
        check(blocks[-1] == "" and all(block.startswith("data: ") for block in blocks[:-1]), "invalid SSE framing")
        frames = [decode(block[6:]) for block in blocks[:-1]]
        expected = 1 if kind == "cancel" else 4
        check(len(frames) == expected + int(kind == "stream"), "unexpected event count")
        for number, frame in enumerate(frames[:expected], 1):
            params = frame.get("params", {})
            check(frame.get("jsonrpc") == "2.0" and "id" not in frame and "error" not in frame and
                  "result" not in frame and frame.get("method") == "notifications/progress" and
                  params.get("progressToken") == identity and type(params.get("progress")) is int and
                  params["progress"] == number, "invalid progress sequence")
        if kind == "cancel":
            check(wire["cancelled_after_first_event"] is True, "missing client cancellation")
            return
        result = require_result(frames[-1], identity)
    else:
        check(wire["media"] == "application/json", "expected a JSON response")
        result = require_result(decode(wire["body"]), identity)
    if kind == "catalog":
        tools = result.get("tools", [])
        check(sorted(item["name"] for item in tools) == ["documents__search", "operations__add"]
              and all(item["inputSchema"].get("type") == "object" for item in tools), "unexpected catalog")
    elif kind == "documents":
        hits = result["structuredContent"]["hits"]
        check([item["id"] for item in hits] == ["DOC-001"], "unexpected document result")
    else:
        total = result["structuredContent"]["total"]
        check(type(total) is int and total == 42, "incorrect arithmetic result")


def verify_terminal(metrics, expected_finished, fd_before, fd_after):
    for key in ZERO_AT_DRAIN:
        check(type(metrics.get(key)) is int and metrics[key] == 0, f"resource still retained or unmeasured: {key}")
    check(metrics["mcpguard_proxy_finished_total"] == expected_finished, "request lifecycle count mismatch")
    check(0 < fd_before and 0 < fd_after <= fd_before + 1, "file descriptor budget exceeded")
    return reconcile(metrics)


def verify_descriptors(terminal):
    samples = terminal["descriptors"]
    cold, ready, end = (Counter(samples[key]) for key in ("cold", "after_first_catalog", "drained"))
    extra = ready - cold
    check(not (cold - ready) and (not extra or
          (len(extra) == 1 and next(iter(extra)).startswith("pipe:[") and
           next(iter(extra)) not in cold and sum(extra.values()) == 2)), "unexpected startup descriptor")
    check(ready == end and sum(ready.values()) == terminal["fd_before"] and
          sum(end.values()) == terminal["fd_after"], "steady-state descriptor mismatch")


def check_evidence(directory, manifest):
    required = manifest["sha256"]
    check(set(required) == SEMANTIC_FILES, "missing or unknown evidence file in manifest")
    check({p.name for p in directory.iterdir()} == SEMANTIC_FILES | {"manifest.json"}, "unexpected evidence directory contents")
    for name, expected in required.items():
        path = directory / name
        check(not path.is_symlink() and path.is_file(), f"invalid evidence file: {name}")
        with path.open("rb") as source:
            check(file_digest(source, "sha256").hexdigest() == expected, f"digest mismatch: {name}")


def verify(directory):
    def load(name):
        return decode((directory / name).read_text(encoding="utf-8"))

    manifest = load("manifest.json")
    if "semantic_evidence_version" not in manifest:
        report = load("report.json")
        with (directory / "report.json").open("rb") as source:
            check(file_digest(source, "sha256").hexdigest() == manifest["sha256"]["report.json"], "legacy report digest mismatch")
        metrics = report["gateway_metrics"]
        return {"scope": "historical_aggregate_only", "binary_sha256": manifest["gateway_sha256"],
                "not_independently_verifiable": ["JSON-RPC and tool result content", "SSE final payload",
                    "per-request cancellation and upstream peer EOF", "FD baseline recovery",
                    *[key for key in ZERO_AT_DRAIN if key not in metrics]],
                "recorded_terminal_gauges": {key: metrics[key] for key in ZERO_AT_DRAIN if key in metrics}}
    version = manifest["semantic_evidence_version"]
    check(type(version) is int and version in (1, 2), "unsupported semantic evidence version")
    check_evidence(directory, manifest)
    plan = load("plan.json")
    wires = load("responses.json")
    terminal = load("terminal.json")
    if version == 2:
        verify_descriptors(terminal)
    peers = load("upstream.json")
    expected_kinds = ("catalog", "documents", "add", "stream", "cancel")
    check(Counter(value["kind"] for value in plan.values()) == Counter(dict.fromkeys(expected_kinds, 2)),
          "unexpected planned request mix")
    ids = {value["trace_id"] for value in plan.values()}
    check(set(plan) == set(wires) and len(plan) == len(ids), "ambiguous planned, wire or trace identities")
    rows = defaultdict(list)
    with (directory / "gateway.jsonl").open(encoding="utf-8") as source:
        for line in source:
            row = decode(line)
            rows[row["trace_id"]].append(row)
    check(set(rows) == ids, "gateway and request trace sets differ")
    cancellations = {identity for identity, case in plan.items() if case["kind"] == "cancel"}
    check(set(peers) == cancellations, "missing or unexpected peer cancellation")
    for identity, case in plan.items():
        wire = wires[identity]
        kind = case["kind"]
        check_response(kind, identity, wire)
        children = rows[case["trace_id"]]
        roots = [entry for entry in children if entry["event"] == "mcp.gateway.receive"]
        check(len(roots) == 1 and roots[0] == children[-1], "expected one final gateway span")
        root = roots[0]
        check(root["span_id"] == wire["gateway_span"] and root["failed"] == (kind == "cancel") and
              root["attributes"].get("http.response.status_code") == 200,
              "gateway terminal does not match client response")
        check(all(entry.get("parent_span_id") == root["span_id"] for entry in children[:-1]), "orphan child span")
        branches = [entry for entry in children if entry["event"] == "mcp.upstream.request"]
        expected_servers = ["documents", "operations"] if kind == "catalog" else [
            "documents" if kind == "documents" else "operations"]
        check(sorted(entry["attributes"]["mcp.upstream.name"] for entry in branches) == expected_servers,
              "upstream branch ownership mismatch")
        if kind == "cancel":
            peer = peers[identity]
            check(peer["trace_id"] == case["trace_id"] and peer["parent_span"] == branches[0]["span_id"]
                  and peer["peer_eof"] is True and peer["sent_events"] == 1
                  and 0 <= peer["eof_ns"] - wire["cancel_ns"] <= 2_000_000_000, "no matched upstream close")
            check(root["attributes"]["mcp.response.termination"] == "interrupted" and
                  branches[0]["attributes"]["mcp.transport.result"] == "cancelled", "missing cancelled lifecycle")
    metrics = terminal["metrics"]
    check(metrics["mcpguard_proxy_cancelled_total"] == len(cancellations), "unexpected gateway cancellation count")
    account = verify_terminal(metrics, len(plan), terminal["fd_before"], terminal["fd_after"])
    delivered = load("collector.json")
    received = Counter((span["traceId"], span["spanId"]) for span in delivered)
    local = Counter((entry["trace_id"], entry["span_id"]) for batch in rows.values() for entry in batch)
    check(local == received and all(value == 1 for value in local.values()), "missing or duplicate collector span")
    check(account["generated"] == len(delivered) == metrics["mcpguard_telemetry_export_spans_delivered_total"],
          "telemetry totals disagree")
    return {"scope": "semantic_lifecycle", "gateway_sha256": manifest["gateway_sha256"],
            "verified_results": len(plan) - len(cancellations), "matched_cancellations": len(cancellations),
            "unique_delivered_spans": len(delivered), "fd_before": terminal["fd_before"], "fd_after": terminal["fd_after"],
            "released_gauges": list(ZERO_AT_DRAIN)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(verify(parser.parse_args().directory), indent=2))
