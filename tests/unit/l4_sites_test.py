import unittest

from tools.l4_decision_sites import decision_sites


class DecisionSiteTest(unittest.TestCase):
    root = {"trace_id": "a", "span_id": "r", "event": "mcp.gateway.receive", "failed": True, "attributes": {}}
    denial = {"trace_id": "a", "span_id": "d", "parent_span_id": "r", "event": "mcp.security.inspect",
              "failed": True, "attributes": {"mcp.security.decision": "DENY", "mcp.upstream.name": "target"}}

    def test_denial_keeps_target_and_unmodified_o7(self):
        result = decision_sites([self.denial, self.root, self.denial])
        self.assertEqual(result["o7"][0]["candidates"][0]["server"], "target")
        [site] = result["decision_sites"][0]["candidates"]
        self.assertEqual((site["server"], site["target_server"]), ("gateway", "target"))

    def test_incomplete_and_conflicting_evidence(self):
        for supplied in ([self.denial], [self.denial, {**self.root, "trace_id": "other"}],
                         [self.denial, self.root, {**self.root, "failed": False}],
                         [self.denial, self.root, {**self.denial, "attributes": {"mcp.security.decision": "ALLOW"}}]):
            with self.subTest(rows=supplied):
                guesses = decision_sites(supplied)["decision_sites"]
                target = next(row for row in guesses if row["trace_id"] == "a")
                self.assertEqual(target["status"], "ABSTAIN")
                self.assertFalse(any(c["evidence"] == "observed" for c in target["candidates"]))

    def test_actual_upstream_failure_is_not_reassigned(self):
        failure = {**self.denial, "event": "mcp.upstream.request",
                   "attributes": {"mcp.upstream.name": "target", "mcp.transport.response_headers": True,
                                  "mcp.transport.result": "ok", "http.response.status_code": 503}}
        result = decision_sites([failure, self.root])
        self.assertEqual(result["decision_sites"], result["o7"])
        self.assertEqual(result["decision_sites"][0]["candidates"][0]["server"], "target")
