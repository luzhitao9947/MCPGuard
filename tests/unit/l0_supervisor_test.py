import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.long_window_status import children, terminal
from tools.l0_release_gate import check_hashes, prereqs, sha


class ReceiptsTest(unittest.TestCase):
    def test_only_vanished_nonleader_threads_can_be_skipped(self):
        tasks = [Path("/proc/100/task") / tid for tid in ("100", "101", "102")]
        with patch.object(Path, "iterdir", return_value=tasks):
            with patch("tools.long_window_status.read_text", side_effect=[FileNotFoundError(), "201 202", "203"]):
                self.assertEqual(children(100), {201, 202, 203})
            with patch("tools.long_window_status.read_text", side_effect=["", "", FileNotFoundError()]):
                with self.assertRaises(FileNotFoundError):
                    children(100)
            with patch("tools.long_window_status.read_text", side_effect=PermissionError()):
                with self.assertRaises(PermissionError):
                    children(100)

    def test_changed_input_and_outside_symlink_are_rejected(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            raw = root / "source"
            raw.mkdir()
            item = raw / "input"
            item.write_bytes(b"frozen")
            receipt = {"input": sha(item)}
            check_hashes(raw, receipt)
            item.write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                check_hashes(raw, receipt)
            other = root / "other"
            other.write_bytes(b"frozen")
            (raw / "alias").symlink_to(other)
            for path in ("alias", "../other"):
                with self.assertRaisesRegex(ValueError, "identity mismatch"):
                    check_hashes(raw, {path: sha(other)})

    def test_gate_cannot_start_with_a_missing_or_interrupted_window(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            state = {"running_experiments": [{"rate": 144, "seconds": 14400, "binary_sha256": "a",
                       "supervisor": "first", "checkpoint": "first-data/checkpoint.json"}],
                     "queued_successor": {"rate": 156, "seconds": 28800, "binary_sha256": "b",
                       "supervisor": "next", "evidence_if_started": "next-data"}}
            with self.assertRaises(FileNotFoundError):
                prereqs(root, state)
            state["running_experiments"][0]["rate"] = 12
            with self.assertRaisesRegex(ValueError, "Different long-run plan"):
                prereqs(root, state)

    def test_terminal_needs_all_receipts_and_one_binary(self):
        for validation, timeline in (("validation", "timeline"), ("s11_acceptance", "s11_timeline")):
            with self.subTest(validator=validation), TemporaryDirectory() as scratch:
                root = Path(scratch)
                report = {"terminal": "completed", "offered": 120, "recorded": 120}
                summary = {"binary_sha256": "fixture", "offers": 120, "staging_drained": True}
                for name in ("report.json", "checkpoint.json"):
                    (root / name).write_text(json.dumps(report))
                (root / "manifest.json").write_text(json.dumps({"gateway_sha256": "fixture"}))
                for stage in ("supervisor", "experiment", validation, timeline):
                    (root / (stage + "-exit.txt")).write_text("0")
                for stage in ("verified" if validation == "validation" else validation, timeline):
                    (root / (stage + ".json")).write_text(json.dumps(summary))
                checked = terminal(root, root, "fixture", 120)
                self.assertTrue(checked["independent_release_verification_required"])
                with self.assertRaisesRegex(ValueError, "proof does not belong"):
                    terminal(root, root, "other", 120)
                (root / "checkpoint.json").write_text(json.dumps({**report, "terminal": "running"}))
                with self.assertRaisesRegex(ValueError, "inconsistent terminal"):
                    terminal(root, root, "fixture", 120)
                (root / (validation + "-exit.txt")).write_text("1")
                with self.assertRaisesRegex(ValueError, "Nonzero supervisor exit"):
                    terminal(root, root, "fixture", 120)
                (root / (validation + "-exit.txt")).unlink()
                with self.assertRaises(FileNotFoundError):
                    terminal(root, root, "fixture", 120)
