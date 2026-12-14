import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from tools import package_v23_acceptance as pack


class ActiveBatchPackageTest(unittest.TestCase):
    def test_captures_only_checkpoint_and_stable_supervisor_metadata(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            live = root / "results" / "recovery"
            supervisor = root / "results" / "supervisor"
            live.mkdir(parents=True)
            supervisor.mkdir()
            (root / "docs").mkdir()
            (root / "docs/v2.3-acceptance-snapshot.md").write_text("fixture")
            (live / "checkpoint.json").write_text('{"terminal":"running","offered":32}')
            (live / "requests.csv").write_text("mutable file")
            (supervisor / "observed-growth.json").write_text('{}')
            (supervisor / "run.log").write_text("mutable log")
            state = {"active_checkpoint": "results/recovery/checkpoint.json", "active_supervisor": "results/supervisor",
                     "evidence_paths": ["results/recovery/checkpoint.json", "results/supervisor/observed-growth.json"]}
            (root / "NEXT_TASK.json").write_text(json.dumps(state))
            output = root / "package.zip"
            with patch.multiple(pack, ROOT=root, ROOT_FILES=("NEXT_TASK.json",), PROJECT_DIRS=(), FREEZES={}, EXTRA_RESULTS=()):
                pack.build(output)
            with zipfile.ZipFile(output) as archive:
                self.assertIn("results/supervisor/observed-growth.json", archive.namelist())
                self.assertEqual(json.loads(archive.read(state["active_checkpoint"]))["offered"], 32)
                self.assertNotIn("results/recovery/requests.csv", archive.namelist())
                self.assertNotIn("results/supervisor/run.log", archive.namelist())
