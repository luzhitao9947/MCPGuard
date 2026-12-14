"""Regression for non-atomic metric publication during SQLite replay."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
import l3_spool_stages as spool


def sample(**overrides):
    values = dict(partial_batches_total=1, replayed_groups_total=3, replayed_spans_total=12,
                  claimed_groups_total=3, claimed_spans_total=12, claimed_bytes_total=1200,
                  replayed_bytes_total=1200, partial_confirmed_spans_total=11, generated_spans_total=0)
    values.update(overrides)
    return {**{spool.PREFIX + k: v for k, v in values.items()},
            "mcpguard_telemetry_export_spans_delivered_total": 11}


class ReplayPollTest(unittest.TestCase):
    def test_old_membership_with_new_bytes_and_partial_ack(self):
        stale = sample(replayed_groups_total=0, replayed_spans_total=0)
        complete = sample()
        with patch.object(spool, "metrics", side_effect=[stale, complete]) as poll:
            self.assertIs(spool.replay_snapshot(0, 1200), complete)
            self.assertEqual(poll.call_count, 2)

    def test_never_merge_partial_observations(self):
        polls = [sample(replayed_groups_total=2), sample(replayed_spans_total=11),
                 sample(partial_confirmed_spans_total=10), sample(claimed_bytes_total=1199),
                 sample(replayed_bytes_total=1201), sample()]
        with patch.object(spool, "metrics", side_effect=polls) as poll:
            self.assertIs(spool.replay_snapshot(0, 1200), polls[-1])
            self.assertEqual(poll.call_count, len(polls))

    def test_timeout_reports_last_observation(self):
        with patch("h2_telemetry_retention.time") as clock, patch.object(
                spool, "metrics", return_value=sample(replayed_groups_total=0)):
            clock.monotonic.side_effect = [0, 0, 5]
            with self.assertRaisesRegex(AssertionError, "last poll .*replayed_groups_total': 0"):
                spool.replay_snapshot(0, 1200)


if __name__ == "__main__":
    unittest.main()
