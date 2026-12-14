"""Counterexamples to joining gateways on one trace or trusting a caller's claimed role."""
from copy import deepcopy
import unittest

from tools.r7_attribution import IDENTITY, ROOT, SECURITY, UPSTREAM, WHITELIST, classify


def denial():
    def span(channel, name, key, parent, failed, method="tools/call", **extra):
        attrs = {**dict(zip(IDENTITY, bindings[channel]["identity"])), "mcp.method": method,
                 "mcp.tool.name": "shared__search", **extra}
        if name != ROOT:
            attrs["mcp.upstream.name"] = "shared"
        return {"event": name, "trace_id": "trace", "parent_span_id": parent, "span_id": key,
                "failed": failed, "attributes": attrs}

    bindings = [{"identity": [name, "tenant", role, "active", 3], "resource": "shared"}
                for name, role in (("outer", "planner"), ("inner", "worker"))]
    rows = {"outer": [span(0, ROOT, "a", "entry", True, **{"http.response.status_code": 200}),
                      span(0, UPSTREAM, "catalog", "a", False, method="tools/list"),
                      span(0, UPSTREAM, "call", "a", True, **{"http.response.status_code": 200,
                           "mcp.transport.result": "ok", "mcp.upstream.tool_error": True})],
            "inner": [span(1, ROOT, "b", "delegate", True, **{"http.response.status_code": 403}),
                      span(1, SECURITY, "deny", "b", True, **{"mcp.security.decision": "DENY"})]}
    return {"trace": "trace", "parent": "entry", "bindings": bindings, "channels": rows,
            "handoffs": [{"trace": "trace", "from": "call", "to": "delegate", "route": "shared"}],
            "control": {"instance_id": "inner", "sole_resource": "shared", "authorization_generation": "active",
                        "revoked_tools": 1, "completed": 3, "submitted": 3, "result": "published"}}


class AttributionTest(unittest.TestCase):
    def abstains(self, item):
        result = classify(item)["attribution"]
        self.assertEqual(result["status"], "ABSTAIN")
        self.assertNotIn("inferred_cause", result)

    def test_actual_decision_and_untrusted_labels(self):
        item = denial()
        prediction = classify(item)["attribution"]
        self.assertEqual((prediction["decision_gateway"], prediction["protected_resource"],
                          prediction["inferred_cause"], prediction["consequence"]),
                         ("inner", ["inner", "shared"], "revoked", "propagated_tool_error"))
        self.assertNotIn("mcp.security.reason", WHITELIST)
        item["case"] = "healthy"
        item["channels"]["inner"][1]["attributes"].update({"fault.outcome": "applied", "role": "planner"})
        self.assertEqual(classify(item)["attribution"], prediction)

    def test_identity_and_channel(self):
        for field in IDENTITY:
            item = denial()
            item["channels"]["inner"][1]["attributes"][field] = "other"
            self.abstains(item)
        item = denial()
        item["channels"]["outer"], item["channels"]["inner"] = item["channels"]["inner"], item["channels"]["outer"]
        self.abstains(item)

    def test_missing_and_duplicate_link(self):
        for key in ("to", "from", "trace", "route"):
            item = denial()
            item["handoffs"][0][key] = "other"
            self.abstains(item)
        item = denial()
        item["handoffs"] *= 2
        self.abstains(item)
        item["handoffs"].clear()
        self.abstains(item)

    def test_unconfirmed_receipt_or_inconsistent_evidence(self):
        item = denial()
        item["control"]["completed"] = 2
        self.abstains(item)
        item = denial()
        copy = deepcopy(item["channels"]["inner"][1])
        copy["failed"] = False
        item["channels"]["inner"].append(copy)
        self.abstains(item)
        item = denial()
        item["channels"]["inner"].pop()
        self.abstains(item)
        item = denial()
        item["channels"]["outer"][2]["attributes"]["mcp.upstream.tool_error"] = False
        self.abstains(item)
