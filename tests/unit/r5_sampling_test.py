import math
import unittest

from tools.r5_development import score
from tools.r5_sampling import edge_score, features, fit_reference, matches_status, select


def span(trace, identity="root", *, parent=None, duration=5, start=0, code=0, name="receive"):
    return {"traceId": trace, "spanId": identity, "parentSpanId": parent, "name": name,
            "startTimeUnixNano": str(start * 1000), "endTimeUnixNano": str((start + duration) * 1000),
            "status": {"code": code}}


def post(*spans, size=100):
    return {"accepted": True, "bytes": size, "spans": list(spans)}


class TailSelection(unittest.TestCase):
    history = [span("a", duration=4), span("b", duration=5), span("c", duration=6)]

    def test_status_vectors(self):
        # Same four configurations as the upstream status_code_test.go table.
        for codes, sequence, expected in (({2}, [1, 0, 1], False), ({1, 2}, [0, 0], False),
                                          ({0}, [0], True), ({0, 1}, [2, 1], True)):
            self.assertEqual(matches_status([span("x", code=i) for i in sequence], codes), expected)

    def test_child_error_preserves_entire_post(self):
        group = post(span("x"), span("x", "s", parent="root", code=2))
        other = post(span("y"))
        self.assertIs(select([other, group], "otel-error", byte_limit=100, span_limit=2)[0], group)
        self.assertEqual(select([group], "otel-error", span_limit=1), [])
        self.assertEqual(select([group], "otel-error", byte_limit=99), [])

    def test_raw_latency_and_equal_paths(self):
        model = fit_reference(self.history)
        query = [span("x", duration=9), span("x", "next", parent="root", duration=11)]
        # Two occurrences in a trace are averaged first. Mean 10 vs reference 5, sample SD 1.
        self.assertEqual(edge_score(query, model), (.5, 5))
        self.assertEqual(edge_score([span("x", duration=0)], model), (.5, 5))
        self.assertEqual(edge_score([span("x", name="unseen")], model), (math.tanh(1), 0))

    def test_topology_uses_best_path(self):
        model = fit_reference(self.history)
        query = [span("x"), span("x", "child", name="inspect", parent="root")]
        self.assertAlmostEqual(edge_score(query, model)[0], math.tanh(.5))
        query.append(span("x", "sibling", name="receive", parent="root"))
        self.assertAlmostEqual(edge_score(query, model)[0], 1 / (1 + math.exp(2.5)))

    def test_rarest_first_and_no_labels(self):
        usual = post(span("x", start=20))
        rare = post(span("y", start=20, duration=10))
        for tagged in (False, True):
            if tagged:
                usual.update(injected=True, label="fault")
                rare.update(label="healthy")
            self.assertEqual(select([usual, rare], "unisage-edge", reference=self.history, byte_limit=100), [rare])

    def test_one_large_group_cannot_starve_later_fitting_group(self):
        big = post(span("x", start=20, duration=10, code=2), size=101)
        small = post(span("y", start=20, code=2))
        for policy in ("otel-error", "unisage-edge"):
            self.assertEqual(select([big, small], policy, reference=self.history, byte_limit=100), [small])
            self.assertEqual(select([big, small], policy, reference=self.history, span_limit=0), [])

    def test_familiar_error_versus_rare_success(self):
        failure = post(span("x", start=20, duration=5, code=2))
        healthy = post(span("y", start=20, duration=15, code=1))
        window = [failure, healthy]
        self.assertEqual(select(window, "unisage-edge", reference=self.history, span_limit=1), [healthy])
        self.assertEqual(select(window, "otel-error", reference=self.history, span_limit=1), [failure])

    def test_missing_does_not_earn_healthy_credit(self):
        labels = {"a": [], "b": [["gateway", "policy_denied"]], "c": []}
        result = score([{"trace_id": "c", "status": "ABSTAIN", "candidates": []}], labels)
        self.assertEqual((result["missing"], result["explicit_abstentions"], result["exact"], result["fn"]),
                         (2, 1, 0, 1))
        with self.assertRaises(ValueError):
            score([{"trace_id": "foreign"}], labels)

    def test_invalid_admission(self):
        x = post(span("x", start=20))
        for batches in ([{**x, "accepted": False}], [post()], [post(span("x"), span("y"))],
                        [post(span("x"), span("x"))], [x, x], [post(span("x"), size=-1)], [x] * 129):
            with self.assertRaises(ValueError):
                select(batches, "otel-error")
        for ref in ([], [span("x")], [span("z", start=19)]):
            with self.assertRaises(ValueError):
                select([x], "unisage-edge", reference=ref)
        for budget in (-1, 1.5, True):
            with self.assertRaises(ValueError):
                select([x], "otel-error", byte_limit=budget)

    def test_bad_ancestry_or_time(self):
        with self.assertRaises(ValueError):
            features([span("x"), span("x", "s", parent="s")])
        with self.assertRaises(ValueError):
            features([span("x", duration=-1)])
