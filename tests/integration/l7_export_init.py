"""Check startup failures before an actual SQLite claim or HTTP handoff."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import tempfile

from l3_async_export import check_wire, drained, ledger, receiver_fixture
from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from p1_otlp_spool import call
from s2_principals import write
from tools.spool_accounting import PREFIX
from tools.v2_stream_experiment import digest
from u9_telemetry_backoff import metrics

ATTEMPTS = "mcpguard_telemetry_export_attempt_total"
INIT = "mcpguard_telemetry_export_init_failures_total"


def verify(binary, root, output, upstream, mode, export, baseline, sync_only):
    def confirmed(port):
        if not sync_only:
            return drained(port, 4)
        snapshot = metrics(port)
        if (snapshot["mcpguard_telemetry_export_spans_delivered_total"] == 4 and
                not any(snapshot[k] for k in (PREFIX + "pending", PREFIX + "staging_spans", "mcpguard_telemetry_queue_depth"))):
            return snapshot

    name = f"{mode}-{export}"
    database = root / f"{name}.sqlite"
    log = output / f"{name}.log"
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, database, ["confirm"])
        env.update(MCPGUARD_OTLP_SPOOL_EXPORT=export)
        if export == "memory":
            del env["MCPGUARD_OTLP_SPOOL"]
            env["MCPGUARD_OTLP_RETENTION"] = "unfiltered"
        with log.open("w") as errors, gateway_process(str(binary), upstream, stderr=errors,
                env={**env, "MCPGUARD_TEST_INIT": mode}) as port:
            call(port)
            if baseline:
                end = wait(lambda: m if (m := metrics(port))[PREFIX + "unknown_batches_total"] == 1 else None)
            elif mode == "offline":
                end = wait(lambda: m if (m := metrics(port))[INIT] >= 2 and m[PREFIX + "pending"] == 1 else None)
                assert end[ATTEMPTS] == 0 and not server.records
                if not sync_only:
                    assert end[PREFIX + "claimed_groups_total"] == 0
            elif mode == "worker":
                end = metrics(port)
                assert not server.records and end[ATTEMPTS] == 0
            else:
                end = wait(lambda: confirmed(port))
                assert end[ATTEMPTS] == 1 and end[INIT] == (2 if mode == "transient" else 0)
        if mode == "worker":
            assert "worker_start_failed" in log.read_text() and not database.exists()
            return {"semantic_call": True, "worker_failed": True, "posts": 0}
        if export == "memory":
            assert not database.exists()
            check_wire(server.records, 1)
            write(output / f"{name}.json", {"metrics": end, "receiver": server.records})
            return {"semantic_call": True, "posts": 1, "init_failures": end[INIT]}
        stopped = ledger(database)
        write(output / f"{name}.json", {"metrics": end, "ledger": stopped})
        if baseline:
            assert end[ATTEMPTS] == 1 and not server.records
            assert stopped == {"groups": [(4, 4, None)], "wire": [(4, 1, 4, None)]}
            return {"posts": 0, "attempt_counter": 1, "unknown": 1}
        if mode == "offline":
            assert stopped == {"groups": [(0, 4, None)], "wire": []}
            with gateway_process(str(binary), upstream, env=env) as port:
                restored = wait(lambda: confirmed(port))
                assert restored[ATTEMPTS] == 1 and restored[PREFIX + "generated_spans_total"] == 0
                if not sync_only:
                    assert restored[PREFIX + "replayed_groups_total"] == 1
            write(output / f"{name}-restarted.json", restored)
        if mode == "exporter":
            assert "export_worker_unavailable_using_sync" in log.read_text()
        check_wire(server.records, 1)
        final = ledger(database)
        assert final == {"groups": [(2, 4, 4)], "wire": [(2, 1, 4, 4)]}
        write(output / f"{name}-final.json", {"receiver": server.records, "ledger": final})
        return {"semantic_call": True, "posts": 1, "unknown": 0, "restarted": mode == "offline",
                "init_failures_before_stop": end[INIT], "attempts_before_stop": end[ATTEMPTS]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--baseline", action="store_true")
    cli.add_argument("--sync-only", action="store_true", help="verify the original synchronous exporter")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    cases = [("offline", "sync" if args.sync_only else "async")]
    if args.sync_only and not args.baseline:
        cases += [("transient", "sync"), ("worker", "sync"), ("transient", "memory")]
    elif not args.baseline:
        cases += [("offline", "sync"), ("transient", "sync"), ("transient", "async"),
                  ("exporter", "async"), ("worker", "async"), ("transient", "memory")]
    with tempfile.TemporaryDirectory(prefix="export-setup-") as tmp, documents_server() as upstream:
        root = Path(tmp)
        output = args.output or root / "evidence"
        output.mkdir()
        results = {f"{m}-{e}": verify(binary, root, output, upstream, m, e, args.baseline, args.sync_only) for m, e in cases}
        write(output / "report.json", results)
        write(output / "manifest.json", {"instrumented_gateway_sha256": digest(binary),
              "runner_sha256": digest(Path(__file__)), "gate_sha256": digest(Path(__file__).with_suffix(".c")),
              "baseline": args.baseline, "sync_only": args.sync_only, "sha256": {item.name: digest(item) for item in output.iterdir()}})
        print(results)
