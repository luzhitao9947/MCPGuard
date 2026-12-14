import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from tools.package_v23_release import STEPS, artifacts, require_checks, sha, write_archive


class PackageTest(unittest.TestCase):
    def test_missing_supervisor_and_rejected_gate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "no successful exit"):
                artifacts(root)
            with self.assertRaisesRegex(ValueError, "not passed"):
                require_checks(root, {"status": "deferred"}, 1)

    def test_step_order_evidence_and_binary_binding(self):
        with TemporaryDirectory() as tmp:
            gate = Path(tmp)
            steps = [{"name": key, "exit_code": 0} for key in STEPS]
            for key in STEPS:
                body = "100% tests passed, 0 tests failed out of 2" if key.endswith("ctest") else "fixture"
                (gate / (key + ".log")).write_text(body)
            (gate / "steps.json").write_text(json.dumps(steps))
            (gate / "long-window-receipts.json").write_text("{}")
            (gate / "installed-packages.json").write_text("{}")
            package = {"SPDXID": "SPDXRef-MCPGuard", "checksums": [{"algorithm": "SHA256", "checksumValue": "fixture"}]}
            (gate / "mcpguard.spdx.json").write_text(json.dumps({"packages": [package]}))
            manifest = {"status": "checks_passed", "gateway_sha256": "fixture",
                        "sha256": {f.name: sha(f) for f in gate.iterdir()}}
            require_checks(gate, manifest, 2)
            with self.assertRaisesRegex(ValueError, "test inventory"):
                require_checks(gate, manifest, 3)
            with self.assertRaisesRegex(ValueError, "different binary"):
                require_checks(gate, {**manifest, "gateway_sha256": "wrong"}, 2)
            steps[-1]["exit_code"] = 1
            (gate / "steps.json").write_text(json.dumps(steps))
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                require_checks(gate, manifest, 2)
            manifest["sha256"]["steps.json"] = sha(gate / "steps.json")
            with self.assertRaisesRegex(ValueError, "failed gate step"):
                require_checks(gate, manifest, 2)

    def test_exclusive_archive_and_path_validation(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            payload = base / "sample.txt"
            payload.write_bytes(b"test-only")
            dest = base / "test.zip"
            info = write_archive({"file": payload}, {"unit_test": True}, dest)
            self.assertEqual(info["sha256"], sha(dest))
            with ZipFile(dest) as archive:
                self.assertEqual(archive.read("file"), b"test-only")
            with self.assertRaises(FileExistsError):
                write_archive({"file": payload}, {}, dest)
            with self.assertRaises(ValueError):
                write_archive({"../file": payload}, {}, base / "bad.zip")
            self.assertFalse((base / "bad.zip").exists())
