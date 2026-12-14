"""Project a completed fresh-spool S11 run onto measured production and export stages."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path

from tools.spool_accounting import PREFIX, reconcile


METRICS = {
    "generated_spans": PREFIX + "generated_spans_total",
    "producer_accepted_spans": PREFIX + "producer_accepted_spans_total",
    "stored_spans": PREFIX + "buffered_spans_total",
    "stored_groups": PREFIX + 'groups_total{outcome="buffered"}',
    "rejected_groups": PREFIX + 'groups_total{outcome="rejected"}',
    "store_transactions": PREFIX + "store_transactions_total",
    "store_us": PREFIX + "store_us_total",
    "evicted_spans": PREFIX + 'loss_spans_total{reason="spool_priority_eviction"}',
    "row_limit_spans": PREFIX + 'loss_spans_total{reason="spool_row_limit"}',
    "export_attempts": "mcpguard_telemetry_export_attempt_total",
    "confirmed_spans": "mcpguard_telemetry_export_spans_delivered_total",
    "unconfirmed_spans": "mcpguard_telemetry_failed_batch_spans_total",
}


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def delta(before, after):
    previous = before["gateway_metrics"] if before else {}
    elapsed = after["elapsed_s"] - (before["elapsed_s"] if before else 0)
    current = after["gateway_metrics"]
    totals = {key: current[metric] - previous.get(metric, 0) for key, metric in METRICS.items()}
    if elapsed <= 0 or min(totals.values()) < 0:
        raise ValueError("Clock or cumulative stage total regressed")
    return {"elapsed_s": elapsed, "totals": totals,
            "per_second": {key: value / elapsed for key, value in totals.items() if key != "store_us"},
            "worker_store_wall_fraction": totals["store_us"] / (elapsed * 1_000_000),
            "pending_start": previous.get(PREFIX + "pending", 0), "pending_end": current[PREFIX + "pending"]}


def project(directory):
    with (directory / "manifest.json").open(encoding="utf-8") as stream:
        manifest = json.load(stream)
    hashes = {name: digest(directory / name) for name in ("periodic.jsonl", "report.json", "experiment.json")}
    if any(value != manifest["sha256"][key] for key, value in hashes.items()):
        raise ValueError("Input hash mismatch")
    report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
    plan = json.loads((directory / "experiment.json").read_text(encoding="utf-8"))
    if not (plan["settings"].get("MCPGUARD_OTLP_SPOOL") and
            int(plan["settings"].get("MCPGUARD_OTLP_SPOOL_WIRE_GROUPS", "1")) == 1 and
            report["terminal"] == "completed" and plan["rate"] * plan["duration_seconds"] == report["offered"]):
        raise ValueError("Expected a completed S11 single-group durable-spool window")
    snapshots = {}
    draining = None
    with (directory / "periodic.jsonl").open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            if row["terminal"] == "running":
                snapshots[row["offered"]] = row
            elif row["terminal"] == "draining":
                draining = row
    if not draining or {**draining, "terminal": "completed"} != report:
        raise ValueError("Missing or conflicting drain checkpoint")
    planned = report["offered"]
    before, refused, after = (snapshots[planned * quarter // 4] for quarter in (1, 3, 4))
    phases = {"healthy": delta(None, before), "collector_refusal": delta(before, refused),
              "recovery": delta(refused, after), "drain": delta(after, draining)}
    metrics = report["gateway_metrics"]
    account = reconcile(metrics)
    collector = report["collector"]
    totals = delta(None, report)["totals"]
    if any(metrics[PREFIX + name] for name in ("pending", "corrupt_batches_total", "expired_batches_total",
                                              "partial_batches_total", "errors_total")):
        raise ValueError("Cannot infer complete single-group closure with incomplete durability outcomes")
    if not (totals["export_attempts"] == collector["confirmed_batches"] + collector["refused_batches"] and
            totals["confirmed_spans"] == collector["confirmed_spans"] and
            totals["unconfirmed_spans"] == collector["refused_spans"] and
            totals["stored_spans"] == totals["evicted_spans"] + totals["confirmed_spans"] + totals["unconfirmed_spans"]):
        raise ValueError("Gateway and collector lifecycle counts do not close")
    return {"gateway_sha256": plan["gateway_sha256"], "source_tree_sha256": plan["source_tree_sha256"],
            "input_sha256": hashes, "analysis_sha256": digest(Path(__file__)), "phase_measurements": phases,
            "closure": {**account, "confirmed_spans": totals["confirmed_spans"],
                        "unconfirmed_spans": totals["unconfirmed_spans"], "unknown_batches": metrics[PREFIX + "unknown_batches_total"],
                        "collector_body_bytes": collector["total_bytes"], "export_attempts": totals["export_attempts"],
                        "confirmed_fraction": totals["confirmed_spans"] / account["generated"]},
            "single_group_interval_ms": 20, "healthy_attempt_ceiling_per_second": 50,
            "unrecorded_in_original": ["group_assembly_time", "producer_queue_wait", "group_payload_bytes_committed",
                                       "replay_spans", "network_export_time"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    args = cli.parse_args()
    print(json.dumps(project(args.directory), indent=2))
