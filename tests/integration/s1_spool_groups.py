"""Measure whether a large catalog disrupts real sibling requests sharing a trace."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import shutil
import sqlite3
import tempfile
from threading import Event
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from h2_telemetry_retention import Receiver, wait
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector
from agents.deterministic import VERSION, exchange, message
from servers.documents import DocumentsHandler
from tools.spool_accounting import reconcile
from tools.v2_stream_experiment import digest, tree_hash


class Catalog(DocumentsHandler):
    def dispatch(self, request):
        assert request["method"] == "tools/list"
        page = int(request["params"].get("cursor", "0"))
        result = {"tools": [{"name": f"page-{page}", "inputSchema": {"type": "object"}}]}
        if page < 7:
            result["nextCursor"] = str(page + 1)
        self.reply(request["id"], result=result)


class Companion(DocumentsHandler):
    ready = {}
    release = Event()

    def dispatch(self, request):
        if request["method"] == "tools/call":
            self.ready[request["id"]].set()
            assert self.release.wait(timeout=8)
        super().dispatch(request)


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def run(binary, directory, candidate, catalog_count=4, large_fits=False):
    directory.mkdir()
    audit = directory / "gateway.jsonl"
    paths = directory / "registry.json"
    identities = [f"companion-{index}" for index in range(3)]
    Companion.ready = {name: Event() for name in identities}
    Companion.release = Event()
    common_trace, large_trace = uuid4().hex, uuid4().hex
    with ExitStack() as stack:
        native = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-s1-")))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.batches, receiver.available = [], True
        start_collector(receiver, stack)
        docs = stack.enter_context(documents_server(Companion))
        catalogs = [stack.enter_context(documents_server(Catalog)) for _ in range(catalog_count)]
        publish(paths, entry("docs", docs), *[
            {"id": f"catalog-{index}", "port": port, "protocol": VERSION, "tools": [f"page-{n}" for n in range(8)]}
            for index, port in enumerate(catalogs)])
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(paths), "MCPGUARD_CATALOG_PAGES": "8",
               "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_OTLP_PORT": str(receiver.server_port),
               "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_OTLP_SPOOL": str(native / "spool.sqlite")}
        gateway = stack.enter_context(gateway_process(str(binary), env=env))
        threads = stack.enter_context(ThreadPoolExecutor(max_workers=3))

        def rpc(method, identity, trace, **params):
            carrier = f"00-{trace}-1234567890abcdef-01"
            result = exchange(gateway, message(method, identity, **params),
                              {"Authorization": "Bearer " + TOKEN, "traceparent": carrier})
            assert result[0] == 200 and result[1]["id"] == identity, result
            return result[1]["result"]

        futures = [threads.submit(rpc, "tools/call", identity, common_trace,
                                  name="docs__search", arguments={"query": "闸门"}) for identity in identities]
        try:
            assert all(event.wait(5) for event in Companion.ready.values()), "Companions failed to start concurrently"
            catalog = rpc("tools/list", "large-directory", large_trace)
            assert len(catalog["tools"]) == 1 + 8 * catalog_count
        finally:
            Companion.release.set()
        assert all(future.result()["structuredContent"]["hits"] for future in futures)
        prefix = "mcpguard_telemetry_spool_"
        if candidate:
            snapshot = wait(lambda: (m if (m := metrics(gateway))[prefix + 'groups_total{outcome="buffered"}'] == 3 + large_fits
                and m[prefix + 'groups_total{outcome="rejected"}'] == 1 - large_fits and m[prefix + "pending"] == 0
                and m["mcpguard_telemetry_export_spans_delivered_total"] == 12 + (4 + 8 * catalog_count) * large_fits else None))
        else:
            snapshot = wait(lambda: m if (m := metrics(gateway))[prefix + "dropped_spans_total"] >= 44 else None)
    records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    accepted = [(span["traceId"], span["spanId"]) for batch in receiver.batches if batch["accepted"] for span in batch["spans"]]
    known = Counter(accepted)
    assert max(known.values(), default=0) <= 1
    scopes = [record for record in records if record["event"] == "mcp.gateway.receive" and record["trace_id"] == common_trace]
    large = [record for record in records if record["trace_id"] == large_trace]
    assert len(scopes) == 3 and len(large) > 32
    delivered_by_root = []
    for root in scopes:
        members = [row for row in records if row["trace_id"] == common_trace and
                   (row is root or row.get("parent_span_id") == root["span_id"])]
        assert len(members) == 4
        delivered_by_root.append(sum(known[(item["trace_id"], item["span_id"])] for item in members))
        if candidate:
            assert len({item["request_group_id"] for item in members}) == 1
            assert sorted(item["group_ordinal"] for item in members) == [1, 2, 3, 4]
    assert delivered_by_root == ([4] * 3 if candidate else [0] * 3)
    report = {"large_spans": len(large), "companion_delivered_by_root": delivered_by_root,
              "large_spans_delivered": sum(known[(item["trace_id"], item["span_id"])] for item in large),
              "gateway_sha256": digest(binary)}
    if candidate:
        account = reconcile(snapshot)
        assert account["loss_spans_by_reason"]["group_span_limit"] == (0 if large_fits else len(large))
        assert account["pre_buffer_worker_losses"] == (0 if large_fits else len(large))
        assert report["large_spans_delivered"] == (len(large) if large_fits else 0)
        report["accounting"] = account
    write(directory / "collector.json", receiver.batches)
    write(directory / "metrics.json", snapshot)
    return report


def migrate(binary, fixture):
    def rows(file):
        with sqlite3.connect(file) as database:
            return (database.execute("PRAGMA user_version").fetchone()[0],
                    database.execute("SELECT id,state,confirmed,spans FROM batches ORDER BY id").fetchall())

    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mcpguard-migration-")))
        db = directory / "copied.sqlite"
        shutil.copyfile(fixture, db)
        db.chmod(0o600)
        before, original = rows(db)
        assert before == 1 and original and all(row[1] in (2, 3, 4, 5, 6) for row in original)
        docs = stack.enter_context(documents_server())
        env = {**env_for("", "off"), "MCPGUARD_OTLP_SPOOL": str(db), "MCPGUARD_OTLP_PORT": "1"}
        stack.enter_context(gateway_process(str(binary), docs, env=env))
        wait(lambda: rows(db)[0] == 3)
        _, upgraded = rows(db)
        assert upgraded == original
        return {"old_version": before, "new_version": 3, "terminal_rows_preserved": len(upgraded),
                "input_sha256": digest(fixture)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--baseline", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--large-groups", action="store_true")
    cli.add_argument("--v2-spool", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s1-groups-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        binary = args.gateway.resolve(strict=True)
        report = {"candidate": run(binary, output / "candidate", True, large_fits=args.large_groups)}
        if args.large_groups:
            report["over_limit"] = run(binary, output / "over-limit", True, catalog_count=7)
        if args.baseline:
            report["baseline"] = run(args.baseline.resolve(strict=True), output / "baseline", False)
        if args.v2_spool:
            report["migration"] = migrate(binary, args.v2_spool)
        write(output / "report.json", report)
        write(output / "manifest.json", {"source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
            "platform": platform.platform(), "sha256": {p.relative_to(output).as_posix(): digest(p)
                for p in sorted(output.rglob("*")) if p.is_file()}})
        print(json.dumps(report))


if __name__ == "__main__":
    main()
