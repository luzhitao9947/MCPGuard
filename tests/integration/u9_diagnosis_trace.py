"""Reject ambiguous or unapplied gateway evidence before assigning an experiment stage."""
import json
from pathlib import Path
import tempfile

from tools.fault_diagnosis import applied_fault_stages, diagnose


def receive(trace_id, span_id="root", status=503):
    return {"event": "mcp.gateway.receive", "trace_id": trace_id, "span_id": span_id,
            "attributes": {"http.response.status_code": status}}


def fault(trace_id, parent="root", outcome="applied"):
    return {"event": "mcp.fault.evaluate", "trace_id": trace_id, "parent_span_id": parent,
            "attributes": {"fault.outcome": outcome, "fault.value": 503, "fault.injection_point": "pre_request"}}


def scenario():
    trace_ids = {"valid", "blocked", "wrong-parent", "multi-request", "multi-fault", "wrong-status", "orphan"}
    rows = [receive(case) for case in trace_ids - {"wrong-status", "orphan"}]
    rows.extend([fault("valid"), fault("blocked", outcome="blocked"), fault("wrong-parent", parent="other"),
                 receive("multi-request", span_id="other"), fault("multi-request"),
                 fault("multi-fault"), fault("multi-fault"), receive("wrong-status", status=502),
                 fault("wrong-status"), fault("orphan"), receive("outside"), fault("outside")])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "gateway.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        stages = applied_fault_stages([path], trace_ids)
    assert stages == {"valid": (503, "pre_request")}, stages
    assert diagnose({"http": {"status": 503}}, "O4", stages["valid"]) == ("pre_request", "gateway")
    assert diagnose({"http": {"status": 502}}, "O4", stages["valid"]) == ("unknown", "unknown")


if __name__ == "__main__":
    scenario()
    print("Ambiguous, unapplied, and mismatched gateway evidence excluded")
