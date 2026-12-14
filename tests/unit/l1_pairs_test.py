import unittest

from tools.l1_paired import compare, conclusion, windows


class PairTest(unittest.TestCase):
    def test_plan_keeps_pairs_and_offer_counts_fixed(self):
        schedule = dict(windows())
        self.assertEqual(len(schedule), 11)
        for index in range(6):
            args = schedule[f"primary-{index}"]
            self.assertEqual(args[args.index("--rates") + 1], "72")
            self.assertEqual(args[args.index("--seconds") + 1], "8")
            self.assertEqual(args[-2:], ["branch", "disjoint"] if index % 2 else ["disjoint", "branch"])

    def test_reject_catalog_starvation_and_client_misses(self):
        def arm(fast, catalog, missed):
            return {"planned": 300, "all": {"goodput_per_s": fast + catalog + 80, "client": {"capacity_miss": missed}},
                    "classes": {name: {"offered": 100, "semantic_success": good, "goodput_per_s": good}
                                for name, good in (("fast", fast), ("catalog", catalog), ("slow", 80))}}
        baseline = arm(40, 60, 0)
        def result(candidate):
            pair = compare({"disjoint": baseline, "branch": candidate})
            return conclusion([pair] * 6)
        self.assertTrue(result(arm(50, 60, 0))["criterion_met"])
        self.assertFalse(result(arm(50, 54, 0))["criterion_met"])
        self.assertIsNone(result(arm(50, 60, 7))["criterion_met"])
        with self.assertRaises(ValueError):
            conclusion([])
