import unittest

from tools.r4_paired import ARMS, compare, conclude, design, wire


def post(trace, epoch=1, accepted=True, offset=1, http=200):
    return {"offset_ns": offset, "epoch": epoch, "response_delay_ns": 0, "accepted": accepted, "http": http,
            "bytes": 100, "content_length": 100, "members": [[trace, "s"]], "sha256": "ab" * 32}


class EqualWire(unittest.TestCase):
    def test_one_budget_over_restart_and_unknown(self):
        history = [post("setup", offset=None), post("lost", accepted=False, http=None), post("replay", epoch=2)]
        job = {"profile": "offline-restart", "limit": 300, "seconds": 8}
        seen, confirmed, traffic = wire(history, job, "sync")
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen - confirmed, {("lost", "s")})
        self.assertEqual(traffic["phases"]["recovery"]["bytes"], 100)
        with self.assertRaisesRegex(ValueError, "wire limit"):
            wire(history, {**job, "limit": 299}, "sync")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            wire(history[:2] + [post("lost", epoch=2)], job, "sync")

    def test_interruption_order_and_group_size(self):
        history = [post(str(i)) for i in range(4)]
        job = {"profile": "intermittent", "limit": 400, "seconds": 4}
        with self.assertRaisesRegex(ValueError, "receiver behavior"):
            wire(history, job, "fixed4")
        history[3].update(http=503, accepted=False)
        history[1]["members"].append(["extra", "r"])
        self.assertEqual(len(wire(history, job, "fixed4")[1]), 4)
        with self.assertRaisesRegex(ValueError, "group bound"):
            wire(history, job, "async")
        history[0]["content_length"] += 1
        with self.assertRaisesRegex(ValueError, "truncated"):
            wire(history, job, "fixed4")

    def test_prespecified_windows_and_unknown_denominator(self):
        old = dict(plan_sha256="shared", goodput=10, p99_us=10, critical_fraction=.5,
                   complete_fraction=.5, omissions=0, traffic={"bytes": 100})
        arms = dict.fromkeys(ARMS, old)
        arms["critical4"] = {**old, "critical_fraction": .6}
        jobs = design(False)
        self.assertEqual(sum(len(j["order"]) for j in jobs), 48)
        self.assertTrue(all(set(j["order"]) == set(ARMS) for j in jobs))
        def outcome():
            return conclude([{"job": j, "arms": arms, "delta": compare(arms)} for j in jobs])["criterion_met"]
        self.assertTrue(outcome())
        arms["critical4"]["complete_fraction"] = .4
        self.assertFalse(outcome())
        arms["critical4"]["critical_fraction"] = None
        self.assertIsNone(outcome())
        arms["critical4"]["plan_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "plan mismatch"):
            outcome()
