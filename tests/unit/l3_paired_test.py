import copy
import unittest

from tools.l3_paired import ARMS, compare, conclude, windows


class DeliveryControls(unittest.TestCase):
    def test_declaration(self):
        planned = list(windows(False))
        self.assertEqual(len(planned) * 3 * 384, 13824)
        self.assertEqual(len({seed for _, seed, _ in planned}), len(planned))
        self.assertEqual(len({order for profile, _, order in planned if profile == "slow"}), 6)
        self.assertFalse(set(planned) & set(windows(True)))

    def test_direction_cost_and_observability(self):
        rows = {key: dict(plan_sha256="fixture", critical_fraction=.7, critical_denominator_incomplete=False,
                          omissions=0, complete_fraction=.5, goodput=10, p99_us=100) for key in ARMS}
        rows["async"]["complete_fraction"] = .55
        self.assertTrue(conclude([compare(rows)] * 6)["criterion_met"])
        for metric, changed in (("p99_us", 111), ("goodput", 9), ("critical_fraction", .66)):
            test = copy.deepcopy(rows)
            test["async"][metric] = changed
            self.assertFalse(conclude([compare(test)] * 6)["criterion_met"])
        for metric, changed in (("critical_denominator_incomplete", True), ("omissions", .03),
                                ("critical_fraction", None)):
            test = copy.deepcopy(rows)
            test["reference"][metric] = changed
            self.assertIsNone(conclude([compare(test)] * 6)["criterion_met"])
        with self.assertRaises(ValueError):
            conclude([compare(rows)] * 5)
        rows["async"]["plan_sha256"] = "unmatched"
        with self.assertRaises(ValueError):
            compare(rows)
