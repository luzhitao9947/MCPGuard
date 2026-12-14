"""Check the phase of a unary gateway denial against two additional local terminal fields."""
from tools.r7_attribution import ROOT, project


def guarded(envelope):
    """Requires full local terminal attributes. A compressed OTLP profile can omit either field."""
    result = project(envelope)
    if result.get("boundary") != "policy_denied":
        return result
    source = envelope["channels"][result["decision_gateway"]]
    terminal = next(row["attributes"] for row in source if row["event"] == ROOT and
                    row["span_id"] == result["linked_span"])
    expected = {"response_policy": ("response_received", "final"), "catalog_gate": (None, "final"),
                "admission_policy": (None, None), "revoked": (None, None)}
    if (terminal.get("mcp.tool.outcome"), terminal.get("mcp.response.commit")) != expected[result["inferred_cause"]]:
        result.update(inferred_cause=None, phase_gap="terminal_disagreement")
    return result
