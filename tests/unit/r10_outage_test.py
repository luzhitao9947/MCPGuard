import json
from pathlib import Path
from hashlib import sha256
import sys
import unittest

from tools.r10_outage import JOB, PLAN, command, design, outage, r4, recovery


def history():
    rows = []
    for i in range(62):
        rows.append(dict(accepted=i == 61, epoch=2 if i == 61 else 1, offset_ns=i * 2 * 10**9,
                         http=200 if i == 61 else None, content_length=10, bytes=10,
                         sha256="ab" * 32, members=[[str(i), "s"]]))
    return rows


class Outage(unittest.TestCase):
    def test_plan_and_budget(self):
        sys.path.insert(0, str(r4.RUNNER.parent))
        try:
            from l1_capacity import schedule
        finally:
            sys.path.remove(str(r4.RUNNER.parent))
        self.assertEqual(design()["jobs"], [JOB])
        self.assertCountEqual(JOB["order"], r4.ARMS)
        for arm in JOB["order"]:
            cmd = command(Path("gateway"), Path("output"), arm)
            rates = [int(s) for s in cmd[cmd.index("--rates") + 1:cmd.index("--seconds")]]
            plan = schedule(rates, int(cmd[cmd.index("--seconds") + 1]), r4.MIX, 1, JOB["seed"], 0)
            self.assertEqual(len(plan), 528)
            self.assertEqual(sha256((json.dumps(plan, indent=2) + "\n").encode()).hexdigest(), PLAN)
            self.assertEqual(int(cmd[cmd.index("--wire-bytes") + 1]), 2097152)

    def test_report_measured_interval(self):
        rows = history()
        self.assertEqual(outage(rows)["observed_ns"], 120 * 10**9)
        rows[-2]["offset_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "120 s"):
            outage(rows)

    def test_missing_interior_and_recovery(self):
        rows = history()
        with self.assertRaisesRegex(ValueError, "gap"):
            outage(rows[:5] + rows[7:])
        with self.assertRaisesRegex(ValueError, "epoch"):
            outage(rows[:-1])
        rows[-1]["offset_ns"] = 1
        with self.assertRaisesRegex(ValueError, "epoch"):
            outage(rows)

    def test_exact_recovery_boundary(self):
        setup = first = {"confirmed": 7}
        replay = {"unknown": 0, "confirmed": 19, "budget_dropped": 4}
        recovery(setup, first, replay, 23, 63, 63)
        for case in [(first, replay, 24, 63), (first, replay, 23, 62),
                     ({"confirmed": 8}, replay, 23, 63),
                     (first, {**replay, "unknown": 1}, 23, 63)]:
            with self.assertRaisesRegex(ValueError, "recovery boundary"):
                recovery(setup, *case, 63)

    def test_no_false_ack_or_unknown_replay(self):
        rows = history()
        attempts, confirmed, traffic = r4.wire(rows, JOB, "sync")
        self.assertEqual((len(attempts), len(confirmed), traffic["bytes"]), (62, 1, 620))
        rows[4].update(http=200, accepted=True)
        with self.assertRaisesRegex(ValueError, "receiver"):
            r4.wire(rows, JOB, "sync")
        rows = history()
        rows[-1]["members"] = rows[0]["members"]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            r4.wire(rows, JOB, "sync")


if __name__ == "__main__":
    unittest.main()
