"""Compare complete critical groups at the boundary of a fixed SQLite row budget."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Event
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, wait
from l3_async_capacity import rows
from l3_export_barrier import BarrierCollector, at
from m4 import env_for
from s2_principals import write
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


def arm(binary, output, database, upstream, plan, mode, limit):
    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), BarrierCollector, bind_and_activate=False))
        server.server_bind()
        server.records, server.first, server.release, server.hold = [], Event(), Event(), True
        start_collector(server, stack)
        env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on",
               "MCPGUARD_OTLP_SPOOL_EXPORT": mode, "MCPGUARD_OTLP_PORT": str(server.server_port),
               "MCPGUARD_OTLP_SPOOL": str(database), "MCPGUARD_OTLP_SPOOL_ROWS": str(limit),
               "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256",
               "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "1"}
        calls = []
        with gateway_process(str(binary), upstream, env=env, include_pid=True) as (port, pid):
            initial = resource_sample(pid)
            try:
                for index, trace in enumerate(plan):
                    if index:
                        at(origin, (20, 50, 80)[index - 1])
                    start = monotonic_ns()
                    rpc = message("tools/call", trace, name="documents__search",
                                  arguments={"query": "fixture-busy" if index else "闸门"})
                    status, reply = exchange(port, rpc, {"Authorization": "Bearer " + TOKEN,
                                             "traceparent": f"00-{trace}-1234567890abcdef-01"})
                    calls.append({"trace": trace, "start_ns": start, "end_ns": monotonic_ns(), "status": status})
                    assert reply["id"] == trace and status == (503 if index else 200)
                    if not index:
                        assert reply["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
                        assert server.first.wait(2)
                        origin = server.records[0]["arrived_ns"]
                    else:
                        assert "error" in reply
                at(origin, 180)
                sampled = monotonic_ns()
                middle = metrics(port)
                table = rows(database)
                at(origin, 300)
            finally:
                released = monotonic_ns()
                server.release.set()

            def finished():
                sample = metrics(port)
                if (sample[PREFIX + "generated_spans_total"] == 16 and
                        sample["mcpguard_telemetry_export_spans_delivered_total"] +
                        sample[PREFIX + 'loss_spans_total{reason="spool_row_limit"}'] == 16 and
                        not any(sample[name] for name in (PREFIX + "pending", PREFIX + "staging_spans",
                                "mcpguard_telemetry_queue_depth", "mcpguard_proxy_request_contexts"))):
                    return sample
            end = wait(finished)
            resources = resource_sample(pid)
    records = server.records
    groups = []
    spans = set()
    for record in records:
        identifiers = {s["traceId"] for s in record["spans"]}
        assert len(record["spans"]) == 4 and len(identifiers) == 1
        groups.extend(identifiers)
        spans.update((s["traceId"], s["spanId"]) for s in record["spans"])
    account = reconcile(end)
    write(output, {"requests": calls, "sample_ns": sampled, "release_ns": released, "sample_metrics": middle,
                   "sample_rows": table, "final_metrics": end, "collector": records, "accounting": account})
    assert records[0]["released_by_test"] and records[0]["reply_started_ns"] >= released
    assert len(groups) == len(set(groups)) and set(groups) <= set(plan) and groups[0] == plan[0]
    assert len(spans) == 4 * len(groups) == end["mcpguard_telemetry_export_spans_delivered_total"]
    assert end[PREFIX + "unknown_batches_total"] == 0 and not end["mcpguard_telemetry_export_failure_total"]
    assert account["buffered"] == len(spans) and account["generated"] == account["producer_accepted"] == 16
    assert len(table) <= limit and calls[-1]["end_ns"] < sampled
    assert end[PREFIX + "export_body_bytes_total"] == sum(r["body_bytes"] for r in records)
    return {"mode": mode, "row_limit": limit, "queue_at_sample": middle["mcpguard_telemetry_queue_depth"],
            "rows_at_sample": len(table), "confirmed_groups": len(groups),
            "confirmed_critical": len(set(groups) & set(plan[1:])), "missed": sorted(set(plan) - set(groups)),
            "confirmed_spans": len(spans), "attempted_bytes": end[PREFIX + "export_body_bytes_total"],
            "row_limit_spans": account["loss_spans_by_reason"]["spool_row_limit"],
            "peak_disk_bytes": end[PREFIX + "disk_peak_bytes"], "peak_rss_kib": resources["peak_rss_kib"],
            "cpu_ticks": resources["cpu_ticks"] - initial["cpu_ticks"],
            "reactor_peak_us": end["mcpguard_reactor_timer_lag_peak_us"],
            "business_success": 1, "upstream_503": 3, "unknown": 0, "duplicate_spans": 0}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--protocol", required=True, type=Path)
    cli.add_argument("--expected-sha256", required=True)
    args = cli.parse_args()
    binary, output = args.gateway.resolve(strict=True), args.output
    assert digest(binary) == args.expected_sha256
    output.mkdir()
    (output / "protocol.md").write_bytes(args.protocol.read_bytes())
    plans = [{"rows": cap, "order": order, "ids": [uuid4().hex for _ in range(4)]}
             for cap in (3, 4) for order in (("sync", "async"), ("async", "sync"))]
    write(output / "plan.json", plans)
    findings = []
    with documents_server(Peer) as peer, tempfile.TemporaryDirectory(prefix="l3-pairs-") as tmp:
        for i, plan in enumerate(plans):
            arms = {mode: arm(binary, output / f"{i}-{mode}.json", Path(tmp) / f"{i}-{mode}.db",
                              peer, plan["ids"], mode, plan["rows"]) for mode in plan["order"]}
            delta = arms["async"]["confirmed_critical"] - arms["sync"]["confirmed_critical"]
            findings.append({"pair": i, "limit": plan["rows"], "arms": arms, "delta": delta})
    write(output / "report.json", {"hypothesis_met": all(p["delta"] >= 0 for p in findings), "pairs": findings})
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print([(p["limit"], p["delta"]) for p in findings])
