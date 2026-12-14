"""Independent coordinate checks and counterexamples for this holdout; run with Python 3.12 -B."""
from hashlib import sha256
import itertools
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from tools.l4_pareto import dominates, exact_count, frontier, verify_inputs


def point(exact, first, second, audit=0, peak=0):
    return {"all": exact, "network": exact, "first_hop_bytes": first, "second_hop_bytes": second,
            "audit_bytes": audit, "disk_peak": peak}


class FrontierChecks(unittest.TestCase):
    def test_no_cross_hop_addition(self):
        first, second = point(10, 100, 40), point(10, 80, 50)
        self.assertTrue(dominates(second, first, "all"))
        self.assertFalse(dominates(second, first, "network"))
        self.assertFalse(dominates(first, second, "network"))

    def test_disk_and_audit_costs_cannot_cancel_out(self):
        points = {"service": point(10, 100, 50, 0, 150), "audit": point(12, 100, 50, 40, 60)}
        self.assertEqual(frontier(points, "network")["frontier"], ["audit", "service"])

    def test_weak_improvement_must_be_strict_on_one_axis(self):
        one = point(10, 100, 45)
        points = {"one": one, "two": one.copy(), "three": point(9, 100, 45)}
        self.assertEqual(frontier(points, "network")["frontier"], ["one", "two"])
        self.assertEqual(frontier(points, "network")["dominated_by"]["three"], ["one", "two"])

    def test_truth_cannot_be_replaced_by_abstention_or_partial_label(self):
        guesses = [{"trace_id": "a", "status": "ABSTAIN", "candidates": []},
                   {"trace_id": "b", "status": "LOCATED", "candidates": [
                       {"server": "host", "boundary": "error", "evidence": "observed"}]}]
        truth = {"a": [], "b": [["host", "error"], ["other", "error"]], "c": []}
        self.assertEqual(exact_count(guesses, truth), 0)
        with self.assertRaisesRegex(ValueError, "repeated"):
            exact_count([*guesses, guesses[0]], truth)

    def test_rejects_digest_and_directory_mismatch(self):
        with TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(json.dumps({"sha256": {"sample": sha256(b"x").hexdigest()}}))
            (root / "sample").write_bytes(b"y")
            with self.assertRaisesRegex(ValueError, "checksum"):
                verify_inputs(root)
            (root / "sample").unlink()
            with self.assertRaisesRegex(ValueError, "cover exactly"):
                verify_inputs(root)

    def test_reproduces_each_observed_window_by_direct_coordinate_comparison(self):
        evidence = json.loads((HERE / "frontier.json").read_text())
        self.assertEqual(len(evidence["windows"]), 3)
        for seed, window in evidence["windows"].items():
            self.assertEqual(len(window["points"]), 8)
            for name, view in window["views"].items():
                metrics = ("first_hop_bytes", "audit_bytes", "disk_peak")
                if name == "network":
                    metrics += ("second_hop_bytes",)
                scaled = {arm: (-row[name], *(row[key] for key in metrics))
                          for arm, row in window["points"].items()}
                dominated = {arm: [] for arm in scaled}
                for left, right in itertools.permutations(scaled, 2):
                    differences = [x - y for x, y in zip(scaled[left], scaled[right], strict=True)]
                    if max(differences) <= 0 and min(differences) < 0:
                        dominated[right].append(left)
                self.assertEqual(sorted(arm for arm in dominated if not dominated[arm]), view["frontier"], seed)
                self.assertEqual({arm: sorted(rivals) for arm, rivals in dominated.items() if rivals},
                                 view["dominated_by"], seed)

    def test_actual_lower_accuracy_arm_uses_fewer_second_hop_bytes(self):
        observed = json.loads((HERE / "frontier.json").read_text())["windows"]["509923"]
        e_plus, g = (observed["points"][arm] for arm in ("E+", "G"))
        self.assertEqual(g["network"] - e_plus["network"], 2)
        self.assertEqual(g["second_hop_bytes"] - e_plus["second_hop_bytes"], 27)
        self.assertFalse(dominates(g, e_plus, "network"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
