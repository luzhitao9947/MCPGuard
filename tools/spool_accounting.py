"""Reconcile a quiescent durability metrics snapshot by lifecycle stage."""
import argparse
import json
from pathlib import Path

PREFIX = "mcpguard_telemetry_spool_"


def reconcile(metrics):
    def value(metric):
        number = metrics[PREFIX + metric]
        if type(number) is not int or number < 0:
            raise ValueError(f"Invalid counter {metric}")
        return number

    if metrics["mcpguard_telemetry_queue_depth"] or value("staging_spans"):
        raise ValueError("Expected a drained producer queue and no retained staging spans")
    losses = {name.split('"')[1]: value(name[len(PREFIX):]) for name in metrics
              if name.startswith(PREFIX + 'loss_spans_total{reason="')}
    generated, admitted = value("generated_spans_total"), value("producer_accepted_spans_total")
    producer_losses = losses["producer_queue_full"] + value("producer_alloc_failed_spans_total")
    buffered = value("buffered_spans_total")
    fallback = value("fallback_spans_total") if PREFIX + "fallback_spans_total" in metrics else 0
    eviction = losses["spool_priority_eviction"]
    worker_losses = sum(losses.values()) - producer_losses - eviction
    if generated != admitted + producer_losses or admitted != buffered + worker_losses + fallback:
        raise ValueError(f"Spans do not balance: {generated=}, {admitted=}, {buffered=}, {worker_losses=}, {producer_losses=}, {fallback=}")
    if fallback and (not value("errors_total") or fallback != admitted):
        raise ValueError("Fallback requires unavailable storage for the entire worker lifetime")
    return {"generated": generated, "producer_losses": producer_losses, "producer_accepted": admitted, "fallback": fallback,
            "buffered": buffered, "pre_buffer_worker_losses": worker_losses, "post_buffer_eviction": eviction,
            "loss_spans_by_reason": losses, "expired_batches": value("expired_batches_total"),
            "corrupt_batches": value("corrupt_batches_total")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    print(json.dumps(reconcile(json.loads(args.snapshot.read_text(encoding="utf-8"))), indent=2))
