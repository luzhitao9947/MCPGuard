"""Exercise OTLP field selection and accounting when private storage is unavailable."""
import argparse
from contextlib import ExitStack
import fcntl
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from time import sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Peer, Receiver, wait
from m4 import env_for
from s2_principals import write
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


def case(binary, peer, database, mode, profile, retention, baseline):
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches = retention == "off", []
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_RETENTION": retention}
        if mode != "memory":
            env.update(MCPGUARD_OTLP_SPOOL=str(database), MCPGUARD_OTLP_SPOOL_PROFILE=profile,
                       MCPGUARD_OTLP_SPOOL_EXPORT="async")
        if mode == "invalid":
            env["MCPGUARD_OTLP_SPOOL_ROWS"] = "0"
        token = {"Authorization": "Bearer " + TOKEN}
        identity = uuid4().hex
        with gateway_process(str(binary), peer, env=env) as port:
            if mode != "memory":
                wait(lambda: metrics(port)[PREFIX + "errors_total"] == 1)
            if retention != "off":
                for attempt, delay in enumerate((.13, .23, 0), 1):
                    assert exchange(port, message("ping", attempt), token)[0] == 200
                    wait(lambda: metrics(port)["mcpguard_telemetry_export_failure_total"] == attempt)
                    sleep(delay)
                receiver.available = True
            request = message("tools/call", identity, name="documents__search", arguments={"query": "fixture-busy"})
            code, _ = exchange(port, request, {**token, "traceparent": f"00-{identity}-1234567890abcdef-01"})
            assert code == 503
            def drained():
                snapshot = metrics(port)
                if (snapshot["mcpguard_telemetry_export_spans_delivered_total"] and
                        not snapshot["mcpguard_telemetry_queue_depth"] and not snapshot["mcpguard_telemetry_critical_pending"]):
                    return snapshot
            final = wait(drained)
    spans = [s for b in receiver.batches for s in b["spans"] if s["traceId"] == identity]
    assert len({s["spanId"] for s in spans}) == len(spans) > 0
    keys = {field["key"] for s in spans for field in s.get("attributes", [])}
    assert TOKEN not in json.dumps(spans)
    if mode == "memory" or baseline:
        assert "mcp.method" in keys
    elif profile == "structure":
        assert not keys, keys
    else:
        assert "mcp.method" not in keys and "mcp.upstream.name" in keys
        assert ("mcp.transport.uploaded_bytes" in keys) == (profile != "diagnostic")
    if retention != "off":
        assert final["mcpguard_telemetry_critical_retained_total"] > 0
    if baseline:
        try:
            reconcile(final)
        except ValueError as error:
            assert "Spans do not balance" in str(error)
        else:
            raise AssertionError("Expected the missing fallback accounting")
    else:
        report = reconcile(final)
        assert report["fallback"] == report["generated"] == report["producer_accepted"]
        assert bool(report["generated"]) == (mode != "memory") and report["buffered"] == 0
        if mode != "memory":
            corrupt = dict(final)
            corrupt[PREFIX + "fallback_spans_total"] -= 1
            try:
                reconcile(corrupt)
            except ValueError:
                pass
            else:
                raise AssertionError("Missing fallback span was not detected")
    return {"mode": mode, "profile": profile, "retention": retention, "delivered_ids": [s["spanId"] for s in spans],
            "attribute_keys": sorted(keys), "metrics": {k: v for k, v in final.items() if k.startswith("mcpguard_telemetry_")}}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--baseline", action="store_true")
    cli.add_argument("--profiles-23", action="store_true", help="use the two original spool profiles")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="l3-unavailable-") as tmp, documents_server(Peer) as upstream:
        root = Path(tmp)
        output = args.output or root / "evidence"
        output.mkdir()
        path = root / "locked.sqlite"
        path.touch(mode=0o600)
        cases = [("locked", "structure", "off")]
        if not args.baseline:
            cases.extend([("invalid", "structure", "off"),
                          ("locked", "diagnostic" if args.profiles_23 else "boundary", "unfiltered"),
                          ("locked", "structure", "critical"),
                          ("locked", "diagnostic" if args.profiles_23 else "diagnostic-upload", "fault-trace"),
                          ("locked", "diagnostic", "off"), ("memory", "full", "off")])
        with path.open("r+b") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            results = [case(binary, upstream, path, *settings, args.baseline) for settings in cases]
            assert path.stat().st_size == 0
        write(output / "report.json", results)
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
              "baseline": args.baseline, "profiles_23": args.profiles_23,
              "sha256": {"report.json": digest(output / "report.json")}})
        print([(r["mode"], r["profile"], r["retention"], len(r["delivered_ids"]), len(r["attribute_keys"])) for r in results])
