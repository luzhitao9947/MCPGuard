"""Observe frozen O7 on an isolated, declared stream and admission holdout."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection, IncompleteRead
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys
import tempfile
from threading import Event
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from p7_subscriptions import parse_event
from s2_principals import write
from s8_diagnostic_spool import MeteredReceiver
from servers.operations import OperationsHandler
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, require_result
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


def frame(value):
    return b"data: " + json.dumps(value).encode() + b"\n\n"


class Arithmetic(OperationsHandler):
    def fixture_reply(self, identity, method, params):
        assert method == "tools/call" and params["arguments"] == {"left": 13, "right": 29}
        case = self.cases[identity]
        event = {"identity": identity, "method": method, "entered_ns": monotonic_ns()}
        self.observations.append(event)
        if case.startswith("queue_"):
            if case == "queue_holder":
                self.entered.set()
                assert self.release.wait(2)
            super().fixture_reply(identity, method, params)
            return

        def progress(ordinal):
            return frame({"jsonrpc": "2.0", "method": "notifications/progress",
                          "params": {"progressToken": identity, "progress": ordinal}})

        final = frame({"jsonrpc": "2.0", "id": identity, "result": {
            "resultType": "complete", "content": [], "structuredContent": {"total": 42}}})
        first = progress(1)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if case == "short_body":
            event["declared_content_length"] = len(first) + len(final)
            self.send_header("Content-Length", str(event["declared_content_length"]))
        self.end_headers()
        self.wfile.write(first)
        event["sent_body_bytes"] = len(first)
        if case == "cancel":
            self.connection.settimeout(3)
            try:
                assert self.connection.recv(1) == b""
            except ConnectionResetError:
                pass
            event["eof_ns"] = monotonic_ns()
            self.closed.set()
        elif case == "slow":
            for ordinal in (2, 3):
                sleep(.05)
                notice = progress(ordinal)
                self.wfile.write(notice)
                event["sent_body_bytes"] += len(notice)
            self.wfile.write(final)
            event["sent_body_bytes"] += len(final)
            event["final_ns"] = monotonic_ns()
        else:
            assert case in {"short_body", "missing_final"}
            self.close_connection = True
            event["ended_before_final"] = True


def observe_stream(port, trace, case):
    rpc = message("tools/call", trace, name="operations__add", arguments={"left": 13, "right": 29})
    rpc["params"]["_meta"]["progressToken"] = trace
    record = {"trace": trace, "started_ns": monotonic_ns()}
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        conn.request("POST", "/mcp", json.dumps(rpc), {"Authorization": "Bearer " + TOKEN,
                     "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "operations__add",
                     "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                     "traceparent": f"00-{trace}-1234567890abcdef-01"})
        with closing(conn.getresponse()) as response:
            record["http"] = response.status
            assert response.status == 200 and response.getheader("Content-Type").startswith("text/event-stream")
            first = parse_event(response)
            assert first["method"] == "notifications/progress"
            assert first["params"]["progress"] == 1 and first["params"]["progressToken"] == trace
            record["first_ns"] = monotonic_ns()
            if case == "cancel":
                record["client_close_ns"] = monotonic_ns()
            elif case == "slow":
                for ordinal in (2, 3):
                    update = parse_event(response)
                    assert update["method"] == "notifications/progress"
                    assert update["params"]["progress"] == ordinal and update["params"]["progressToken"] == trace
                final = require_result(parse_event(response), trace)
                assert final["structuredContent"]["total"] == 42 and parse_event(response) is None
                record.update(final_total=42, final_ns=monotonic_ns(), progress=3)
            else:
                try:
                    response.read()
                except (IncompleteRead, ConnectionResetError) as exc:
                    record["wire_failure"] = type(exc).__name__
                else:
                    raise AssertionError("Expected a downstream stream interruption")
    if case == "cancel":
        assert Arithmetic.closed.wait(1.5)
        assert metrics(port)["mcpguard_proxy_cancelled_total"] >= 1
    record["finished_ns"] = monotonic_ns()
    return record


def observe_queue(port, ids):
    def call(name):
        identity = ids[name]
        started = monotonic_ns()
        rpc = message("tools/call", identity, name="operations__add", arguments={"left": 13, "right": 29})
        status, body = exchange(port, rpc, {"Authorization": "Bearer " + TOKEN,
                                            "traceparent": f"00-{identity}-1234567890abcdef-01"})
        assert body["jsonrpc"] == "2.0" and body["id"] == identity
        if name == "queue_full":
            assert status == 503 and "error" in body
        else:
            assert status == 200 and require_result(body, identity)["structuredContent"]["total"] == 42
        return {"trace": identity, "started_ns": started, "finished_ns": monotonic_ns(), "http": status}

    with ThreadPoolExecutor(2) as threads:
        holder = threads.submit(call, "queue_holder")
        try:
            assert Arithmetic.entered.wait(1)
            queued = threads.submit(call, "queue_served")
            wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1, seconds=1)
            rejected = call("queue_full")
            observed = metrics(port)
            assert observed['mcpguard_response_reason_total{reason="gateway_queue_full"}'] == 1
            assert not holder.done() and not queued.done()
        finally:
            Arithmetic.release.set()
        return [holder.result(timeout=3), queued.result(timeout=3), rejected]


def collect(binary, out, root, profile, design, blocks, ids):
    out.mkdir()
    Arithmetic.observations = []
    Arithmetic.cases = {trace: name for name, trace in ids.items()}
    Arithmetic.entered, Arithmetic.release, Arithmetic.closed = Event(), Event(), Event()
    clients = []
    with ExitStack() as stack:
        peer = stack.enter_context(documents_server(Arithmetic))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches, collector.wire_bytes = True, [], []
        start_collector(collector, stack)
        routes = out / "routes.json"
        publish(routes, entry("operations", peer, {"name": "add", "effect": "READ_ONLY"}))
        env = {**env_for("", "off"), **design["settings"], "MCPGUARD_ROUTE_CONFIG": str(routes),
               "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_TRACE_LOG": str(out / "audit.jsonl"),
               "MCPGUARD_OTLP_SPOOL": str(root / (profile + ".sqlite")), "MCPGUARD_OTLP_SPOOL_PROFILE": profile,
               "MCPGUARD_OTLP_PORT": str(collector.server_port)}
        with gateway_process(str(binary), env=env) as port:
            for case in blocks:
                if case == "queue":
                    clients.extend(observe_queue(port, ids))
                else:
                    clients.append(observe_stream(port, ids[case], case))
                wait(lambda: metrics(port)["mcpguard_proxy_request_contexts"] == 0)

            def drained():
                current = metrics(port)
                if any(current[key] for key in ZERO_AT_DRAIN):
                    return None
                return current if len(collector.batches) == len(ids) else None

            try:
                terminal = wait(drained)
            except AssertionError:
                current = metrics(port)
                write(out / "terminal-unsettled.json", current)
                write(out / "collector-unsettled.json", collector.batches)
                print({"pending": {key: current[key] for key in ZERO_AT_DRAIN if current[key]},
                       "received_batches": len(collector.batches)})
                raise
    assert {row["trace"] for row in clients} == set(ids.values())
    assert Counter(row["identity"] for row in Arithmetic.observations) == Counter(
        identity for case, identity in ids.items() if case != "queue_full")
    assert all(batch["accepted"] for batch in collector.batches)
    assert sum(collector.wire_bytes) == terminal["mcpguard_telemetry_spool_export_body_bytes_total"]
    delivered = [(span["traceId"], span["spanId"]) for batch in collector.batches for span in batch["spans"]]
    local = [(row["trace_id"], row["span_id"]) for row in read_rows([out / "audit.jsonl"])]
    assert len(set(delivered)) == len(delivered) and sorted(delivered) == sorted(local)
    assert len(delivered) == terminal["mcpguard_telemetry_export_spans_delivered_total"]
    write(out / "collector.json", collector.batches)
    write(out / "wire-bytes.json", collector.wire_bytes)
    write(out / "client.json", clients)
    write(out / "peer.json", Arithmetic.observations)
    write(out / "terminal.json", terminal)
    return collector.batches, sum(collector.wire_bytes)


def classify(frozen, root, batches):
    # Invoke the frozen CLI as a separate process. Supply only shuffled, unlabeled collector observations.
    observed = [{"accepted": True, "spans": group["spans"]} for group in batches]
    Random(8774).shuffle(observed)
    path = root / (uuid4().hex + ".json")
    write(path, observed)
    start = monotonic_ns()
    result = subprocess.check_output([sys.executable, "-B", "-m", "tools.o7_spool", str(path)],
                                     cwd=frozen, text=True, timeout=10)
    return json.loads(result), monotonic_ns() - start, digest(path)


def score(truth, predictions):
    by_id = {item["trace_id"]: item for item in predictions}
    assert len(by_id) == len(predictions) and by_id.keys() == truth.keys()
    counts = Counter()
    for trace, expected in truth.items():
        guess = by_id[trace]
        found = {(row["server"], row["boundary"]) for row in guess["candidates"] if row["evidence"] == "observed"}
        if guess["status"] == "ABSTAIN":
            counts["abstentions"] += 1
        elif guess["status"] == "HEALTHY":
            counts["false_healthy" if expected else "exact_healthy"] += 1
        elif not expected:
            counts["false_alarms"] += 1
        else:
            counts["exact_fault" if found == {tuple(expected)} else "other_diagnosis"] += 1
    return {key: counts[key] for key in ("exact_healthy", "exact_fault", "abstentions", "false_healthy",
                                          "false_alarms", "other_diagnosis")}


def run(binary, design_dir, output, native):
    frozen = binary.parent.parent
    spec = design_dir / "preregistered.json"
    design = json.loads(spec.read_text(encoding="utf-8"))
    commit = json.loads((design_dir / "commitment.json").read_text(encoding="utf-8-sig"))
    assert digest(spec) == commit["design_sha256"]
    assert digest(frozen / "tools/o7_spool.py") == commit["o7_sha256"]
    assert digest(frozen / "tools/fault_diagnosis.py") == commit["rules_sha256"]
    seed = design["seeds"][binary.parent.name]
    blocks = design["blocks"].copy()
    Random(seed).shuffle(blocks)
    ids = {name: uuid4().hex for name in design["expected"]}
    truth = {trace: design["expected"][name] for name, trace in ids.items()}
    shutil.copyfile(spec, output / "preregistered.json")
    write(output / "truth.json", {"seed": seed, "block_order": blocks, "ids": ids, "labels": truth})
    results = {}
    for profile in design["arms"]:
        out = output / profile
        batches, charged = collect(binary, out, native, profile, design, blocks, ids)
        predictions, elapsed, input_hash = classify(frozen, native, batches)
        write(out / "predictions.json", predictions)
        results[profile] = {"cases": len(truth), "otlp_body_bytes": charged, "diagnosis_process_ns": elapsed,
                            "input_sha256": input_hash, **score(truth, predictions)}
    write(output / "report.json", results)
    write(output / "manifest.json", {**commit, "gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {str(item.relative_to(output)): digest(item) for item in output.rglob("*") if item.is_file()}})
    print(json.dumps(results))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("design", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.mkdir()
    with tempfile.TemporaryDirectory(prefix="mcpguard-stream-holdout-") as sandbox:
        run(args.gateway.resolve(strict=True), args.design.resolve(strict=True), args.output.resolve(), Path(sandbox))
