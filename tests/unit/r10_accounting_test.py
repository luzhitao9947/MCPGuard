from contextlib import closing
import sqlite3
import unittest

from tools.r10_accounting_check import PREFIX, check
from tools.r2_accounting import REASONS, close


def counters(*, full=(4, 3), partial=(4, 3), unknown=(4, 3), accepted=3, batches=1,
             bounds=(5, 6), legacy=0, pending=(0, 0), errors=0):
    """Small balanced R2 window. All legacy spans were claimed at startup."""
    m = {"mcpguard_telemetry_queue_depth": 0, PREFIX + "staging_spans": 0,
         PREFIX + "inflight_groups": 0, PREFIX + "pending": int(bool(pending[0]))}
    for reason in REASONS:
        for kind in ("", "critical_"):
            m[PREFIX + kind + 'loss_spans_total{reason="' + reason + '"}'] = 0

    def set_total(name, n):
        m[PREFIX + name + "_total"] = n

    for i, suffix in enumerate(("_spans", "_critical_spans")):
        attempts = full[i] + partial[i] + unknown[i]
        replayed = 0 if i else legacy
        generated = attempts - replayed + pending[i]
        for stage in ("generated", "assembled", "buffered", "accepted" if i else "producer_accepted"):
            set_total(stage + suffix, generated)
        for stage in ("opening", "replayed"):
            set_total(stage + suffix, replayed)
        for stage in ("claimed", "attempt"):
            set_total(stage + suffix, attempts)
        for stage in ("producer_alloc_failed", "fallback", "corrupt", "expired", "budget"):
            set_total(stage + suffix, 0)
        for stage, count in (("fully_confirmed", full), ("partial_batch", partial), ("unknown", unknown)):
            set_total(stage + suffix, count[i])
    for field in ("expired_batches", "corrupt_batches", "recovered_unknown_spans"):
        set_total(field, 0)
    set_total("opening_unclassified_spans", legacy)
    set_total("claimed_unclassified_spans", legacy)
    set_total("partial_confirmed_spans", accepted)
    set_total("partial_batches", batches)
    set_total("errors", errors)
    set_total("confirmed_critical_min", bounds[0])
    set_total("confirmed_critical_max", bounds[1])
    m["mcpguard_telemetry_export_spans_delivered_total"] = full[0] + accepted
    m["mcpguard_telemetry_failed_batch_spans_total"] = partial[0] - accepted + unknown[0]
    return m


class CriticalBounds(unittest.TestCase):
    def test_partial_reply_cannot_be_made_exact(self):
        network = check({"metrics": counters()})["network"]
        self.assertEqual(network["critical_confirmed_range"], [5, 6])
        self.assertIsNone(network["critical_fraction"])
        for pair in ((5, 5), (6, 6), (4, 6)):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "confirmation interval"):
                check(counters(bounds=pair))

    def test_partial_count_and_valid_degenerate_intervals(self):
        for n in (0, 2, True):
            with self.subTest(n=n), self.assertRaises(ValueError):
                check(counters(batches=n))
        self.assertEqual(check(counters(partial=(4, 4), bounds=(6, 6)))["network"]["critical_fraction"], 6 / 10)
        self.assertEqual(check(counters(accepted=0, bounds=(3, 3)))["network"]["critical_fraction"], 3 / 9)
        with self.assertRaisesRegex(ValueError, "batch count"):
            check(counters(accepted=4, bounds=(6, 6)))

    def test_legacy_full_confirmation_does_not_reclassify(self):
        opts = dict(legacy=1, partial=(0, 0), unknown=(0, 0), accepted=0, batches=0)
        self.assertEqual(check(counters(**opts, bounds=(3, 4)))["network"]["critical_confirmed_range"], [3, 4])
        with self.assertRaisesRegex(ValueError, "confirmation interval"):
            check(counters(**opts, bounds=(3, 3)))

    def test_multiple_partial_batches_keep_partition_uncertainty(self):
        # A completely critical 3-span group confirms 2, an ordinary 3-span group confirms 1.
        # The aggregate alone cannot prove that partition.
        m = counters(partial=(6, 3), batches=2, bounds=(5, 5))
        self.assertEqual(close(m)["critical_fraction"], 5 / 9)
        result = check(m)["network"]
        self.assertEqual(result["reported_critical_range"], [5, 5])
        self.assertEqual(result["critical_confirmed_range"], [3, 6])
        self.assertIsNone(result["critical_fraction"])
        with self.assertRaisesRegex(ValueError, "confirmation interval"):
            check(counters(partial=(6, 3), accepted=1, batches=2, bounds=(3, 5)))


class StoppedInventory(unittest.TestCase):
    def test_terminal_sqlite_rollback_after_full_ack(self):
        # Exercise a real SQLite rollback without starting a gateway or touching a spool.
        m = counters(partial=(0, 0), unknown=(0, 0), accepted=0, batches=0, bounds=(3, 3), errors=1)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE batches(state, spans, confirmed);
                CREATE TABLE deliveries(state, groups, spans, confirmed);
                INSERT INTO batches VALUES(1, 4, NULL);
                INSERT INTO deliveries VALUES(1, 1, 4, NULL);
                CREATE TRIGGER interrupt_finish BEFORE UPDATE ON batches
                BEGIN SELECT RAISE(ABORT, 'finish failed'); END;
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "finish failed"), db:
                db.execute("UPDATE deliveries SET state=2, confirmed=4")
                db.execute("UPDATE batches SET state=2, confirmed=4")
            ledger = {"groups": db.execute("SELECT * FROM batches").fetchall(),
                      "wire": db.execute("SELECT * FROM deliveries").fetchall()}
        record = check(m, ledger)
        self.assertEqual(record["network"]["critical_fraction"], 1)
        self.assertEqual(record["network"]["confirmed"], 4)
        self.assertEqual(record["sqlite"]["inflight_wire_spans"], 4)
        self.assertEqual(record["sqlite"]["inflight_group_spans"], 4)
        self.assertEqual(record["sqlite"]["status"], "UNSETTLED")

    def test_finish_failure_preserves_ack_without_durable_closure(self):
        m = counters(errors=1, batches=0)
        self.assertEqual(check(m)["sqlite"]["status"], "UNKNOWN")
        for state, delivery in ((1, 1), (1, 3), (3, 1)):
            with self.subTest(state=state, delivery=delivery):
                ledger = {"groups": [[state, 4, None if state == 1 else 3]],
                          "wire": [[delivery, 1, 4, None if delivery == 1 else 3]]}
                result = check(m, ledger)
                self.assertEqual(result["network"]["confirmed"], 7)
                self.assertEqual(result["sqlite"]["status"], "UNSETTLED")

    def test_both_tables_required_for_no_open_rows(self):
        receipt = {"ledger": {"groups": [[3, 4, 3], [4, 4, None], [2, 4, 4]],
                              "wire": [[3, 1, 4, 3], [4, 1, 4, None], [2, 1, 4, 4]]}}
        self.assertEqual(check(counters(), receipt)["sqlite"]["status"], "NO_OPEN_ROWS")
        self.assertEqual(check(counters(), [[2, 1, 4, 3]])["sqlite"]["status"], "UNKNOWN")

    def test_invalid_terminal_receipts_cannot_certify_no_open_rows(self):
        for row in ([3, 1, 4, 4], [3, 1, 4, None], [2, 1, 4, 3], [4, 1, 4, 0], [2, 2, 65, 65]):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "SQLite delivery"):
                check(counters(), {"groups": [], "wire": [row]})

    def test_restart_uses_pending_counts_from_grouped_inventory(self):
        m = counters(pending=(4, 3))
        self.assertEqual(check(m, [[0, 1, 4, 3]])["sqlite"]["status"], "PENDING")
        for ledger in (None, [], [[0, 2, 4, 3]], [[0, 1, 4, 2]], [[0, 1, 4, 3]] * 2):
            with self.subTest(ledger=ledger), self.assertRaises(ValueError):
                check(m, ledger)
