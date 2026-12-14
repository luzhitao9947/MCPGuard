"""Measure a fixed number of refused OTLP batches against identical real pending groups."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from time import monotonic_ns, sleep

from m1 import documents_server, gateway_process
from m4 import env_for
from h2_telemetry_retention import Peer, wait
from p1_otlp_spool import call
from l3_spool_stages import write
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message
from tools.spool_accounting import PREFIX
from tools.v2_stream_experiment import digest, tree_hash


CRITICAL = (0, 3, 6, 9, 12, 15)
GROUPS = 20


class Boundary(Collector):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        spans = json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        status = 503 if len(self.server.receipts) < self.server.refuse else 200
        self.server.receipts.append({"at_ns": monotonic_ns(), "status": status, "body_bytes": len(body),
            "members": [[span["traceId"], span["spanId"]] for span in spans]})
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def produce(binary, docs, collector, env, native, output):
    source, seed = native / "source.sqlite", native / "seed.sqlite"
    collector.refuse, collector.receipts = 4, []
    requests = {}
    with gateway_process(str(binary), docs, env={**env, "MCPGUARD_OTLP_SPOOL": str(source)}) as gateway:
        for attempt, pause in enumerate((.15, .25, .45, 0), 1):
            call(gateway)
            wait(lambda: metrics(gateway)["mcpguard_telemetry_export_failure_total"] == attempt)
            sleep(pause)
        for index in range(GROUPS):
            trace = f"{index + 1:032x}"
            query = "fixture-busy" if index in CRITICAL else "fixture"
            rpc = message("tools/call", index, name="documents__search", arguments={"query": query})
            status, response = exchange(gateway, rpc, {"Authorization": "Bearer " + TOKEN,
                "traceparent": f"00-{trace}-1234567890abcdef-01"})
            assert status == (503 if index in CRITICAL else 200) and response["id"] == index
            requests[trace] = {"ordinal": index, "business_http": status}
        wait(lambda: metrics(gateway)[PREFIX + "pending"] == GROUPS)
        with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(seed)) as snapshot:
            original.backup(snapshot)

    with closing(sqlite3.connect(seed)) as db:
        rows = db.execute("SELECT id,important,payload FROM batches WHERE state=0 ORDER BY id").fetchall()
    assert len(rows) == GROUPS
    for identifier, important, payload in rows:
        spans = json.loads(payload)
        [trace] = {span["traceId"] for span in spans}
        assert len(spans) == 4 and bool(important) == (requests[trace]["ordinal"] in CRITICAL)
        requests[trace].update(row=identifier, important=bool(important), bytes=len(payload),
                               critical_spans=sum(span["status"]["code"] == 2 for span in spans),
                               span_ids=[span["spanId"] for span in spans])
    assert all("row" in item for item in requests.values())
    write(output / "cohort.json", requests)
    write(output / "warmup.json", collector.receipts)
    return seed, requests


def measure(binary, docs, collector, env, native, output, seed, cohort, width, refusals):
    output.mkdir()
    copy = native / (output.name + ".sqlite")
    shutil.copyfile(seed, copy)
    copy.chmod(0o600)
    assert digest(copy) == digest(seed)
    collector.refuse, collector.receipts = refusals, []
    settings = {**env, "MCPGUARD_OTLP_SPOOL": str(copy), "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": str(width)}
    with gateway_process(str(binary), docs, env=settings) as gateway:
        final = wait(lambda: snap if (snap := metrics(gateway))[PREFIX + "replayed_groups_total"] == GROUPS
                     and snap[PREFIX + "pending"] == 0 else None, seconds=6)
    with closing(sqlite3.connect(copy)) as db:
        members = db.execute("SELECT id,wire_id,state,spans,confirmed FROM batches WHERE id>=? ORDER BY id",
                             (min(case["row"] for case in cohort.values()),)).fetchall()
        deliveries = db.execute("SELECT id,state,groups,spans,confirmed FROM deliveries WHERE id>=? ORDER BY id",
                                (min(case["row"] for case in cohort.values()),)).fetchall()
    assert len(members) == GROUPS and len(deliveries) == len(collector.receipts)
    by_id = {row[0]: row[1:] for row in members}
    by_wire = {row[0]: row[1:] for row in deliveries}
    known = Counter((trace, span) for trace, record in cohort.items() for span in record["span_ids"])
    observed = Counter(tuple(identity) for receipt in collector.receipts for identity in receipt["members"])
    assert observed == known and max(observed.values()) == 1
    unknown = []
    for receipt in collector.receipts:
        trace_ids = list(dict.fromkeys(trace for trace, _ in receipt["members"]))
        ids = [cohort[trace]["row"] for trace in trace_ids]
        [wire] = {by_id[row][0] for row in ids}
        state = 4 if receipt["status"] == 503 else 2
        count = len(receipt["members"])
        assert by_wire[wire] == (state, len(ids), count, None if state == 4 else count)
        assert all(by_id[row] == (wire, state, 4, None if state == 4 else 4) for row in ids)
        if state == 4:
            unknown.extend(trace_ids)
    assert final[PREFIX + "generated_spans_total"] == 0 and final[PREFIX + "replayed_spans_total"] == len(known)
    assert final[PREFIX + "errors_total"] == final[PREFIX + "dropped_spans_total"] == 0
    assert final[PREFIX + "unknown_batches_total"] == refusals
    assert final[PREFIX + "export_body_bytes_total"] == sum(r["body_bytes"] for r in collector.receipts)
    assert final["mcpguard_telemetry_failed_batch_spans_total"] == len(unknown) * 4
    assert final["mcpguard_telemetry_export_spans_delivered_total"] == len(known) - len(unknown) * 4
    failed_critical = sum(cohort[trace]["critical_spans"] for trace in unknown)
    result = {"width": width, "refused_batches": refusals, "attempts": len(collector.receipts),
              "unknown_groups": len(unknown), "unknown_spans": len(unknown) * 4,
              "unknown_critical_groups": sum(cohort[trace]["important"] for trace in unknown),
              "unknown_critical_spans": failed_critical, "confirmed_groups": GROUPS - len(unknown),
              "confirmed_critical_spans": sum(case["critical_spans"] for case in cohort.values()) - failed_critical,
              "uploaded_bytes": final[PREFIX + "export_body_bytes_total"], "duplicates": 0}
    write(output / "collector.json", collector.receipts)
    write(output / "metrics.json", final)
    write(output / "ledger.json", {"members": members, "deliveries": deliveries})
    write(output / "report.json", result)
    return result


def verify(binary, native, output):
    results = {}
    with ExitStack() as stack:
        docs = stack.enter_context(documents_server(Peer))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Boundary, bind_and_activate=False))
        collector.server_bind()
        start_collector(collector, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL_ROWS": "128",
               "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "512", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "2048"}
        seed, cohort = produce(binary, docs, collector, env, native, output)
        for refusals in (0, 2):
            for pair, widths in enumerate(((1, 8), (8, 1)), 1):
                for width in widths:
                    label = f"refuse-{refusals}-pair-{pair}-width-{width}"
                    results[label] = measure(binary, docs, collector, env, native, output / label, seed, cohort, width, refusals)
                    print(label, json.dumps(results[label]), flush=True)
        assert all(not row["unknown_groups"] for row in results.values() if not row["refused_batches"])
        supported = all(results[f"refuse-2-pair-{pair}-width-8"][field] > results[f"refuse-2-pair-{pair}-width-1"][field]
                        for pair in (1, 2) for field in ("unknown_groups", "unknown_critical_groups"))
        write(output / "report.json", {"measurements": results, "more_unknown_groups_and_critical_groups": supported})
        shutil.copyfile(seed, output / "seed.sqlite")
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
            "design_sha256": digest(output / "design.md"), "runner_sha256": digest(Path(__file__)),
            "settings": {key: env[key] for key in env if key.startswith("MCPGUARD_OTLP_")},
            "sha256": {str(path.relative_to(output)): digest(path) for path in output.rglob("*") if path.is_file()}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if not args.output.is_dir() or {path.name for path in args.output.iterdir()} != {"design.md"}:
        parser.error("Provide an output directory containing only the predeclared design.md")
    with tempfile.TemporaryDirectory(prefix="l3-wire-boundary-") as scratch:
        verify(args.gateway.resolve(strict=True), Path(scratch), args.output)
