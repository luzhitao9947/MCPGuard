"""Supplement R2 counter closure with critical interval and stopped SQLite inventory checks."""
import argparse
import json
from pathlib import Path

from tools.r2_accounting import close
from tools.spool_accounting import PREFIX


def natural(n):
    return type(n) is int and n >= 0


def valid_receipt(state, spans, confirmed, *, member=False):
    if state == 2:
        return natural(confirmed) and confirmed == spans
    if state == 3:
        # When several groups share one partial reply only the delivery has a count.
        return (member and confirmed is None) or (natural(confirmed) and confirmed < spans)
    return confirmed is None


def inventory(ledger, pending_groups):
    """R2 records both SQLite tables. R4 records a GROUP BY state over batches only."""
    if not natural(pending_groups):
        raise ValueError("pending group counter")
    if ledger is None:
        if pending_groups:
            raise ValueError("pending inventory required")
        return (0, 0), {"status": "UNKNOWN"}
    if isinstance(ledger, dict):
        ledger = ledger.get("ledger", ledger)
    pending = (0, 0, 0)
    inflight = 0
    wire = None
    if isinstance(ledger, list):
        states = set()
        for state, groups, spans, critical in ledger:
            if (not all(map(natural, (state, groups, spans, critical))) or state > 6 or state in states
                    or not 0 < groups <= spans <= 48 * groups or critical > spans):
                raise ValueError("invalid grouped SQLite inventory")
            states.add(state)
            if state == 0:
                pending = (groups, spans, critical)
            if state == 1:
                inflight = spans
    else:
        for state, spans, confirmed in ledger["groups"]:
            if (not natural(state) or state > 6 or not natural(spans) or not 1 <= spans <= 48
                    or not valid_receipt(state, spans, confirmed, member=True)):
                raise ValueError("invalid SQLite group")
            if state == 0:
                raise ValueError("pending requires grouped inventory with critical counts")
            if state == 1:
                inflight += spans
        wire = 0
        for state, groups, spans, confirmed in ledger["wire"]:
            if (not all(map(natural, (state, groups, spans))) or not 1 <= state <= 5
                    or not 1 <= groups <= 8 or not groups <= spans <= min(64, 48 * groups)
                    or not valid_receipt(state, spans, confirmed)):
                raise ValueError("invalid SQLite delivery")
            if state == 1:
                wire += spans
    if pending[0] != pending_groups:
        raise ValueError("SQLite pending groups disagree with metrics")
    # Terminal rows may be evicted. This describes open rows, never proves ACK history.
    status = ("UNSETTLED" if inflight or wire else "PENDING" if pending_groups else
              "UNKNOWN" if wire is None else "NO_OPEN_ROWS")
    return pending[1:], {"status": status, "pending_groups": pending_groups,
                          "inflight_group_spans": inflight, "inflight_wire_spans": wire}


def check(snapshot, ledger=None):
    metrics = snapshot.get("metrics", snapshot)

    def count(name):
        n = metrics[PREFIX + name + "_total"]
        if not natural(n):
            raise ValueError("invalid counter " + name)
        return n

    pending, storage = inventory(ledger, metrics[PREFIX + "pending"])
    network = close(metrics, pending=pending)
    errors = count("errors")
    storage["spool_errors"] = errors
    legacy = network["legacy_claimed"]
    if (count("opening_unclassified_spans") + count("opening_critical_spans") > count("opening_spans")
            or legacy + count("replayed_critical_spans") > count("replayed_spans")):
        raise ValueError("overlapping legacy and known critical spans")
    full = count("fully_confirmed_critical_spans")
    partial = network["partial"]
    critical = count("partial_batch_critical_spans")
    accepted = count("partial_confirmed_spans")
    batches = count("partial_batches")
    rejected = partial - accepted
    # The C counter increments only after commit. A failed finish can hide a batch.
    if batches > rejected or (partial and not rejected) or (not errors and partial > 64 * batches):
        raise ValueError("partial batch count")
    lower = full + max(0, critical - rejected)
    upper = min(network["confirmed"], full + min(critical, accepted) + legacy)
    # Even if every unconfirmed span were critical, the rest must be confirmed.
    mandatory = network["confirmed"] - (network["claimed"] - count("claimed_critical_spans") - legacy)
    low, high = network["critical_confirmed_range"]
    single = not partial or rejected == 1 or (not errors and batches == 1)
    if (not lower <= low <= high <= upper or high < mandatory
            or (single and (low != lower or (not legacy and high != upper)))):
        raise ValueError("critical confirmation interval")
    # Without per-batch membership the aggregate admits multiple partitions. Keep
    # the sender's range for diagnosis but publish only independently justified bounds.
    if [low, high] != [lower, upper]:
        network["reported_critical_range"] = [low, high]
        network["critical_confirmed_range"] = [lower, upper]
        network["critical_fraction"] = None
    network["delivery_scope"] = "spool_only"
    return {"network": network, "sqlite": storage}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("snapshot", type=Path, help="R2 result or raw R4 metrics")
    cli.add_argument("--ledger", type=Path, help="stopped R2 receipts or R4 before-restart inventory")
    cli.add_argument("--require-drained", action="store_true", help="require both SQLite tables without open rows")
    args = cli.parse_args()
    report = check(json.loads(args.snapshot.read_bytes()), json.loads(args.ledger.read_bytes()) if args.ledger else None)
    print(json.dumps(report, indent=2))
    status = report["sqlite"]["status"]
    if status == "UNSETTLED" or (args.require_drained and status != "NO_OPEN_ROWS"):
        raise SystemExit(1)
