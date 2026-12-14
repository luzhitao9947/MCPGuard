"""Exercise terminal ordering for queued cancellation and delayed responses."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import Receiver, wait
from m4 import env_for, rule
from s4_disjoint_queue import Slow
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def cancel_queued(binary, directory):
    audit = directory / "cancel.jsonl"
    identity = uuid4().hex
    with (tempfile.TemporaryDirectory(prefix="s5-spool-") as directory_name, ExitStack() as stack):
        native = Path(directory_name)
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches = True, []
        start_collector(collector, stack)
        Slow.work.clear()
        Slow.entered.clear()
        Slow.release.clear()
        upstream = stack.enter_context(documents_server(Slow))
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_MAX_ACTIVE": "1", "MCPGUARD_MAX_QUEUE": "4", "MCPGUARD_QUEUE_MS": "2500",
               "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_OTLP_SPOOL": str(native / "spool.sqlite"),
               "MCPGUARD_OTLP_PORT": str(collector.server_port)}
        port = stack.enter_context(gateway_process(str(binary), upstream, env=env))
        executor = stack.enter_context(ThreadPoolExecutor(1))
        args = {"name": "documents__search", "arguments": {"query": "check"}}
        auth = {"Authorization": "Bearer " + TOKEN}
        held = executor.submit(exchange, port, message("tools/call", "holder", **args), auth)
        try:
            assert Slow.entered.wait(2)
            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                headers = {**auth, "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                           "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": args["name"],
                           "traceparent": f"00-{identity}-1234567890abcdef-01"}
                client.request("POST", "/mcp", json.dumps(message("tools/call", "cancelled", **args)), headers)
                wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
            wait(lambda: metrics(port)["mcpguard_proxy_queue_cancelled_total"] == 1)
            assert Slow.work == ["holder"]
        finally:
            Slow.release.set()
        assert held.result(timeout=3)[0] == 200
        wait(lambda: any(span["traceId"] == identity for batch in collector.batches if batch["accepted"]
                         for span in batch["spans"]))
    rows = [row for line in audit.read_text(encoding="utf-8").splitlines()
            if (row := json.loads(line))["trace_id"] == identity]
    events = [row["event"] for row in rows]
    assert events == ["mcp.protocol.validate", "mcp.gateway.queue", "mcp.gateway.receive"], events
    assert [row["group_ordinal"] for row in rows] == [1, 2, 3]
    deliveries = [span for batch in collector.batches if batch["accepted"] for span in batch["spans"]
                  if span["traceId"] == identity]
    assert {span["spanId"] for span in deliveries} == {row["span_id"] for row in rows}
    write(directory / "cancel-delivered.json", deliveries)
    return {"events": events, "spans_delivered": len(deliveries), "cancelled_request_dispatched": False}


def delay_deadline(binary, output, tracing):
    faults = output / "delay.json"
    write(faults, {"rules": [rule("bounded-delay", "delay", value=160)]})
    env = {**env_for(faults), "MCPGUARD_DEADLINE_MS": "160", "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN}
    if tracing:
        env["MCPGUARD_TRACE_LOG"] = str(output / "deadline.jsonl")
    with (documents_server(Slow) as upstream, gateway_process(str(binary), upstream, env=env) as gateway):
        auth = {"Authorization": "Bearer " + TOKEN}
        request = message("tools/call", "bounded-delay", name="documents__search", arguments={"query": "check"})
        status, result = exchange(gateway, request, auth)
        snapshot = metrics(gateway)
        write(output / ("deadline-traced-metrics.json" if tracing else "deadline-untraced-metrics.json"), snapshot)
        assert status == 504 and result["id"] == "bounded-delay", (status, result)
        assert exchange(gateway, message("ping", "still-live"), auth)[0] == 200
        assert snapshot['mcpguard_response_reason_total{reason="gateway_request_deadline"}'] == 1
    return {"deadline_ms": 160, "fault_delay_ms": 160, "http_status": status, "subsequent_ping": 200,
            "trace_enabled": tracing}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="s5-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        report = {"gateway_sha256": digest(binary), "cancel": cancel_queued(binary, output),
                  "fault_deadline": [delay_deadline(binary, output, tracing) for tracing in (False, True)]}
        write(output / "report.json", report)
        write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
            "runner_sha256": digest(Path(__file__)), "sha256": {path.name: digest(path) for path in output.iterdir()}})
        print(json.dumps(report))
