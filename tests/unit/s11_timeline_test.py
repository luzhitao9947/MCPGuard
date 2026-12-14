from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.s11_acceptance import REQUIRED_FILES, verify
from tools.s11_timeline import GAUGES, RESOURCE_MAX, verify_timeline


def sample(offers, elapsed, confirmed, refused, terminal="running"):
    return {"terminal": terminal, "offered": offers, "recorded": offers, "elapsed_s": elapsed,
            "counts": {"fast:200": offers}, "collector": {"confirmed_batches": confirmed, "refused_batches": refused},
            "resources": dict.fromkeys(RESOURCE_MAX, 1), "gateway_metrics": dict.fromkeys(GAUGES, 0)}


class TimelineTest(unittest.TestCase):
    def check(self, series):
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            final = sample(8, 8.2, 3, 1, "completed")
            files = {"periodic.jsonl": "\n".join(map(json.dumps, series)) + "\n", "report.json": json.dumps(final)}
            hashes = {}
            for name, content in files.items():
                payload = content.encode()
                (directory / name).write_bytes(payload)
                hashes[name] = sha256(payload).hexdigest()
            (directory / "manifest.json").write_text(json.dumps({"duration_seconds": 8, "rate": 1,
                "gateway_sha256": "fixture", "sha256": hashes}), encoding="utf-8")
            return verify_timeline(directory)

    def test_preserves_refusal_and_recovery(self):
        summary = self.check([sample(4, 3.1, 1, 1), sample(8, 7.1, 2, 1), sample(8, 8.2, 3, 1, "draining")])
        self.assertEqual(summary["checkpoints"], 3)
        self.assertEqual(summary["first_refusal_observed_s"], 3.1)
        self.assertEqual(summary["post_restore_delivery_observed_s"], 7.1)
        self.assertEqual(summary["running_checkpoint_deltas"]["crosses_transition"],
                         {"sampled_offers": 8, "outcomes_recorded": {"fast:200": 8}})

    def test_rejects_missing_checkpoint(self):
        with self.assertRaisesRegex(ValueError, "Unexpected checkpoint order"):
            self.check([sample(8, 7.1, 2, 1), sample(8, 8.2, 3, 1, "draining")])

    def test_rejects_regressed_total_even_with_valid_file_hash(self):
        with self.assertRaisesRegex(ValueError, "Collector totals regressed"):
            self.check([sample(4, 3.1, 2, 1), sample(8, 7.1, 1, 1), sample(8, 8.2, 3, 1, "draining")])

    def test_rejects_final_report_mismatch(self):
        with self.assertRaisesRegex(ValueError, "does not prove"):
            self.check([sample(4, 3.1, 1, 1), sample(8, 7.1, 2, 1), sample(8, 8.2, 4, 1, "draining")])


class AcceptanceInputsTest(unittest.TestCase):
    def verify_fixture(self, duration, experiment_rate=144, missing=None):
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            manifest = {"duration_seconds": duration, "rate": 144}
            hashes = {}
            for name in REQUIRED_FILES:
                body = {**manifest, "rate": experiment_rate} if name == "experiment.json" else {}
                payload = json.dumps(body).encode()
                (directory / name).write_bytes(payload)
                if name != missing:
                    hashes[name] = sha256(payload).hexdigest()
            (directory / "manifest.json").write_text(json.dumps({**manifest, "sha256": hashes}), encoding="utf-8")
            return verify(directory)

    def test_refuses_unhashed_request_ledger(self):
        with self.assertRaisesRegex(ValueError, "Manifest omits required artifacts: requests.csv"):
            self.verify_fixture(8, missing="requests.csv")

    def test_refuses_conflicting_experiment_rate(self):
        with self.assertRaisesRegex(ValueError, "Experiment configuration and manifest must agree"):
            self.verify_fixture(8, experiment_rate=145)

    def test_refuses_unbounded_offer_count_before_loading_ledger(self):
        with self.assertRaisesRegex(ValueError, "Invalid duration or offer rate"):
            self.verify_fixture(10**15)
