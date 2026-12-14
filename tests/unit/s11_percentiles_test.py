from statistics import quantiles
import unittest

from tools.s11_acceptance import UpperTailP95


class PercentilesTest(unittest.TestCase):
    def test_matches_reference_and_upper_tail_capacity(self):
        for count in (0, 1, 2, 19, 20, 21, 101, 257, 30001):
            duplicated = [(index * 37) % 25 - 12 for index in range(count)]
            for values in (duplicated, sorted(duplicated), sorted(duplicated, reverse=True), list(range(count))):
                with self.subTest(count=count):
                    tail = UpperTailP95(count)
                    for value in values:
                        tail.add(value)
                    expected = quantiles(values, n=100, method="inclusive")[94] if count > 1 else None
                    self.assertEqual(tail.percentile(), expected)
                    self.assertLessEqual(len(tail.heap), count // 20 + 2)
