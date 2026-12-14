import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from tools.l1_offer_gaps import describe

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from l1_capacity import attach_phases


class TimingTest(unittest.TestCase):
    def test_partial_trace_and_setup(self):
        first = {"trace_id": "one", "span_id": "call", "event": "mcp.upstream.request",
                 "duration_us": 9, "failed": False, "attributes": {"mcp.upstream.name": "local",
                 "mcp.method": "tools/call", "mcp.first_byte_us": 5}}
        root = {**first, "event": "mcp.gateway.receive", "span_id": "root"}
        with TemporaryDirectory() as scratch:
            audit = Path(scratch) / "log"
            audit.write_text("\n".join(map(json.dumps, [{**root, "trace_id": "setup"}, first, root])))
            rows = [{"sent": True, "trace_id": "one"}, {"sent": True, "trace_id": "two"}, {"sent": False}]
            self.assertEqual(attach_phases(rows, audit), {"matched_spans": 2, "sent_without_terminal": 1})
            self.assertIsNone(rows[0]["phases"][0]["connect_us"])
            self.assertEqual(rows[0]["phases"][0]["first_byte_us"], 5)
            with self.assertRaisesRegex(ValueError, "Repeated trace ID"):
                attach_phases([rows[0], rows[0]], audit)
            for extra in (root, {**root, "span_id": "new"}):
                audit.write_text(json.dumps(root) + "\n" + json.dumps(extra))
                with self.assertRaises(ValueError):
                    attach_phases([{"sent": True, "trace_id": "one"}], audit)

    def test_fragment_order_and_missing_indices(self):
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            (directory / "experiment.json").write_text(json.dumps({"rate": 1, "duration_seconds": 20,
                 "mix": ["slow"], "gateway_sha256": "fixture", "runner_sha256": "fixture"}))
            log = directory / "requests.csv"
            header = "index,kind,status,client_state,schedule_lag_us,result_us,stream_progress\n"
            rows = [f"{i},slow,,schedule_miss,,,0\n" if i in (1, 2) else
                    f"{i},slow,200,answered,1,2,0\n" for i in reversed(range(10))]
            log.write_text(header + "".join(rows) + "10,sl")
            result = describe(directory, 0, 10)
            self.assertEqual(result["max_consecutive_schedule_miss"], 2)
            self.assertEqual(result["counts"]["200"], 8)
            for broken in (rows[:-1], rows + rows[:1], [row.replace("slow", "fast") for row in rows]):
                log.write_text(header + "".join(broken))
                with self.assertRaises(ValueError):
                    describe(directory, 0, 10)
