"""Alter one in-memory observation and its checksum. The archive remains read-only."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from check import ROOT, PREFIX, audit


class CrossCheck(unittest.TestCase):
    def reject(self, name, change):
        sums = ROOT / "SHA256SUMS"
        record = ROOT / PREFIX / name
        raw = record.read_bytes()
        value = json.loads(raw)
        change(value)
        changed = json.dumps(value).encode()
        updated = sums.read_bytes().replace(sha256(raw).hexdigest().encode(), sha256(changed).hexdigest().encode())
        self.assertNotEqual(updated, sums.read_bytes())
        actual = Path.read_bytes

        def read(p):
            if p == sums:
                return updated
            if p == record:
                return changed
            return actual(p)
        with patch.object(Path, "read_bytes", read), self.assertRaises(AssertionError):
            audit("export")

    def test_crossed_parent(self):
        def change(rows):
            event = next(row for row in rows if row["event"] == "mcp.tool.execute")
            event["parent_span_id"] = "0"*16
        self.reject("round-retry/upstream.json", change)

    def test_duplicate_execution(self):
        def change(rows):
            rows.append(deepcopy(next(row for row in rows if row["event"] == "mcp.tool.execute")))
        self.reject("round-ab/upstream.json", change)

    def test_unmatched_definition(self):
        def change(row):
            row["diagnostics__probe"]["current_digest"] = "0"*64
        self.reject("round-hidden/definitions.json", change)

    def test_clip_off_last_tool(self):
        self.reject("round-ab/calls.json", lambda data: data["calls"].pop())

    def test_unrelated_refusal(self):
        def change(data):
            data["calls"][-1]["reason"] = "invalid_token"
        self.reject("round-hidden/calls.json", change)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions")
    unittest.main()
