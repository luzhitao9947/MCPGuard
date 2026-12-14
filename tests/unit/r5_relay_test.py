from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.r5_relay import critical, encode, fits, observations, packet, project, recover, send
from tools.r6_oracle import predict
from tools.r6_validation import check_file, frontier, reconcile


class RelayTest(unittest.TestCase):
    span = {"traceId": "x", "spanId": "s", "name": "mcp.upstream.request", "status": {"code": 2},
            "attributes": [{"key": "mcp.transport.uploaded_bytes", "value": {"intValue": "31"}},
                           {"key": "mcp.transport.result", "value": {"stringValue": "ok"}},
                           {"key": "other", "value": {"stringValue": "redact"}}]}

    def test_projection(self):
        def keys(span, arm):
            return {a["key"] for a in project(span, arm).get("attributes", [])}
        self.assertEqual(keys(self.span, "D"), set())
        self.assertEqual(keys(self.span, "E"), {"mcp.transport.result"})
        for arm in ("G", "E+"):
            self.assertEqual(keys(self.span, arm), {"mcp.transport.result", "mcp.transport.uploaded_bytes"})
            self.assertEqual(keys({**self.span, "status": {"code": 0}}, arm), {"mcp.transport.result"})
        large = {"key": "mcp.upstream.name", "value": {"stringValue": "q" * 1024}}
        self.assertFalse(keys({**self.span, "attributes": [large, *self.span["attributes"]]}, "G"))
        self.assertTrue(critical(self.span))
        self.assertEqual(encode("tools/call"), b'"tools\\/call"')

    def test_preflight_budget(self):
        small, large = packet([self.span]), packet([self.span, self.span])
        self.assertEqual(list(fits([large, small], first=len(small), span=2)), [small])
        self.assertEqual(list(fits([large, small], first=len(large), span=1)), [small])
        with self.assertRaises(ValueError):
            send([small], len(small) - 1)

    def test_short_spool_and_wrong_hash(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "spool"
            for contents in (b"x", b"\x00\x00\x00\x02x"):
                path.write_bytes(contents)
                with self.assertRaises(ValueError):
                    recover(path)
        with self.assertRaises(ValueError):
            check_file({"bytes": 1, "allocated": 1, "sha256": sha256(b"x").hexdigest()}, b"y", 1)

    def test_disjoint_process_input(self):
        self.assertEqual(predict(b"\n\n")["predictions"], [])
        terminal = {**self.span, "name": "mcp.gateway.receive"}
        raw = {"event": terminal["name"], "trace_id": "x", "span_id": "s", "failed": True, "attributes": {}}
        result = predict(packet([terminal]) + b"\n\n" + encode(raw) + b"\n")["predictions"]
        self.assertEqual([p["status"] for p in result], ["ABSTAIN"])
        with self.assertRaises(ValueError):
            predict(encode(raw))

    def test_frontier_strict_dominance(self):
        same = {"exact": 5, "bytes": 20, "cpu": 9}
        points = {"a": same, "b": same, "c": {**same, "bytes": 22, "cpu": 7}, "d": {**same, "exact": 4}}
        self.assertEqual(frontier(points, ("bytes",))["frontier"], ["a", "b"])
        self.assertEqual(frontier(points, ("bytes", "cpu"))["frontier"], ["a", "b", "c"])

    def test_real_source_and_fabricated_receipt(self):
        root = Path(__file__).resolve().parents[2] / "results/r5-validation-20261214/source"
        manifest = json.loads((root / "manifest.json").read_text())
        groups, ids, ref = observations(root, manifest["warm"])
        self.assertEqual((len(ids), sum(map(len, groups)), len(ref)), (16, 64, 24))
        row = {"arm": "A", "first": [{"bytes": 1}], "second": []}
        limits = {"first": 16384, "span": 32, "disk": 8192, "audit": 0}
        with self.assertRaisesRegex(ValueError, "first-hop"):
            reconcile(row, limits, groups, ids, ref, {})
