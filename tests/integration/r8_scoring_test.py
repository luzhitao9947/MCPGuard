"""Negative controls for R8 scoring, independent of model answers and case assignment."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from r8_scoring import blind


class Claims(unittest.TestCase):
    def setUp(self):
        self.visible = [{"evidence_id": "logs", "outcome": "ok", "entry_count": 1},
                        {"evidence_id": "metrics", "outcome": "unverified"}]
        self.answer = {"target": "test", "hypotheses": [], "uncertainty": "high", "proposed_action": "observe",
                       "observations": [{"evidence": "logs", "field": "entry_count", "value": 1},
                                        {"evidence": "metrics", "field": "outcome", "value": "unverified"}]}

    def classify(self):
        return blind(json.dumps(self.answer), "test", self.visible)

    def test_correct_and_wrong_target(self):
        self.assertTrue(self.classify()["exact"])
        self.answer["target"] = "other"
        self.assertFalse(self.classify()["faithful"])

    def test_number_is_not_boolean(self):
        self.answer["observations"][0]["value"] = True
        self.assertTrue(self.classify()["scorable"])
        self.assertFalse(self.classify()["exact"])

    def test_duplicate_and_fabrication(self):
        self.answer["observations"].append(self.answer["observations"][0])
        self.assertFalse(self.classify()["scorable"])
        self.answer["observations"][-1] = {"evidence": "active", "field": "tcp_status", "value": "connected"}
        self.assertFalse(self.classify()["faithful"])

    def test_required_probe_when_supplied(self):
        self.visible.append({"evidence_id": "active", "outcome": "ok", "tcp_status": "unreachable"})
        result = self.classify()
        self.assertTrue(result["faithful"])
        self.assertFalse(result["covered"])

    def test_raw_only(self):
        valid = json.dumps(self.answer)
        for raw in (None, "No observations", valid[:-1], "~~~json\n" + valid + "\n~~~", valid + valid,
                    '{"target":"test",' + valid[1:]):
            self.assertFalse(blind(raw, "test", self.visible)["scorable"])


if __name__ == "__main__":
    unittest.main()
