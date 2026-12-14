"""Close process-local sampled OTLP counters at a drained cut. Historical snapshots stay unchanged."""
import argparse
import json
from pathlib import Path

from tools.spool_accounting import PREFIX, reconcile

REASONS = {"producer_queue_full", "group_staging_full", "group_span_limit", "group_byte_limit",
           "span_serialization_limit", "group_incomplete", "allocation_failure", "spool_row_limit",
           "spool_byte_limit", "spool_priority_eviction", "spool_transaction_failure",
           "group_staging_expired", "shutdown_loss"}


def close(snapshot, pending=(0, 0)):
    def value(field):
        result = snapshot[PREFIX + field + "_total"]
        if type(result) is not int or result < 0:
            raise ValueError("Invalid counter " + field)
        return result

    def check(ok, label):
        if not ok:
            raise ValueError(label)

    base = reconcile(snapshot)
    check(len(pending) == 2 and all(type(n) is int for n in pending) and 0 <= pending[1] <= pending[0],
          "invalid pending inventory")
    check(snapshot[PREFIX + "inflight_groups"] == 0 and
          snapshot[PREFIX + "pending"] <= pending[0] <= 48 * snapshot[PREFIX + "pending"], "pending delivery")
    loss = base["loss_spans_by_reason"]
    critical = {name.split('"')[1]: n for name, n in snapshot.items()
                if name.startswith(PREFIX + 'critical_loss_spans_total{reason="')}
    check(critical.keys() == loss.keys() == REASONS, "missing loss category")
    check(all(type(n) is int and 0 <= n <= loss[k] for k, n in critical.items()), "invalid critical loss")
    check(not critical["spool_priority_eviction"], "cannot evict a critical group")
    for suffix, losses in [("spans", loss), ("critical_spans", critical)]:
        def count(stage):
            return value(stage + "_" + suffix)
        generated = count("generated")
        admitted = count("producer_accepted" if suffix == "spans" else "accepted")
        alloc = count("producer_alloc_failed")
        producer = losses["producer_queue_full"] + alloc
        check(alloc <= losses["allocation_failure"], "allocation loss")
        check(generated == admitted + producer, "producer " + suffix)
        storage = sum(losses[k] for k in ("spool_row_limit", "spool_byte_limit", "spool_transaction_failure"))
        eviction = losses["spool_priority_eviction"]
        assembly = sum(losses.values()) - producer - storage - eviction
        check(admitted == count("assembled") + assembly + count("fallback"), "assembly " + suffix)
        check(count("assembled") == count("buffered") + storage, "persistence " + suffix)
        check(count("opening") + count("buffered") ==
              count("claimed") + eviction + count("expired") + count("corrupt") +
              pending[int(suffix == "critical_spans")], "ledger " + suffix)
        check(count("claimed") == count("budget") + count("attempt"), "claim " + suffix)
        check(count("attempt") == count("fully_confirmed") + count("partial_batch") + count("unknown"),
              "wire " + suffix)
    for stage in ("generated", "assembled", "buffered", "opening", "claimed", "replayed", "expired", "corrupt",
                  "fallback", "fully_confirmed", "partial_batch", "unknown", "attempt", "budget"):
        check(value(stage + "_critical_spans") <= value(stage + "_spans"), "critical subset: " + stage)
    check(value("accepted_critical_spans") <= base["producer_accepted"], "accepted subset")
    check(value("replayed_spans") <= min(value("opening_spans"), value("claimed_spans")), "replay count")
    check(value("replayed_critical_spans") <= min(value("opening_critical_spans"), value("claimed_critical_spans")),
          "critical replay count")
    legacy = value("claimed_unclassified_spans")
    check(legacy <= min(value("opening_unclassified_spans"), value("replayed_spans")), "legacy count")
    check(legacy + value("claimed_critical_spans") <= value("claimed_spans"), "legacy overlap")
    check(value("partial_confirmed_spans") <= value("partial_batch_spans"), "partial acceptance")
    delivered = value("fully_confirmed_spans") + value("partial_confirmed_spans")
    low, high = value("confirmed_critical_min"), value("confirmed_critical_max")
    check(value("fully_confirmed_critical_spans") <= low <= high <= min(delivered,
          value("fully_confirmed_critical_spans") + value("partial_batch_critical_spans") + legacy),
          "critical confirmation bounds")
    if not base["fallback"]:
        check(delivered == snapshot["mcpguard_telemetry_export_spans_delivered_total"], "confirmed spans")
        check(value("attempt_spans") - delivered == snapshot["mcpguard_telemetry_failed_batch_spans_total"],
              "unconfirmed spans")
    current = not (value("opening_spans") or base["fallback"] or pending[0])
    return {"generated": base["generated"], "critical_generated": value("generated_critical_spans"),
            "critical_accepted": value("accepted_critical_spans"), "critical_losses": critical,
            "claimed": value("claimed_spans"), "confirmed": delivered, "partial": value("partial_batch_spans"),
            "attempted": value("attempt_spans"), "budget_dropped": value("budget_spans"),
            "unknown": value("unknown_spans"), "recovered_unknown": value("recovered_unknown_spans"),
            "critical_confirmed_range": [low, high], "legacy_claimed": legacy,
            "critical_fraction": low / value("generated_critical_spans")
            if current and low == high and value("generated_critical_spans") else None}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("snapshot", type=Path)
    print(json.dumps(close(json.loads(cli.parse_args().snapshot.read_bytes())), indent=2))
