"""Collect synthetic wire, gateway and peer observations for the independent L0.2 verifier."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import tempfile
from threading import Lock
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from h2_telemetry_retention import Receiver, wait
from m4 import env_for
from s2_principals import write
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, verify
from tools.v2_stream_experiment import digest, tree_hash
from tools.v2_stream_soak import PacedOperations
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from l0_semantics_test import check_mutations


class MeasuredPeer(PacedOperations):
    def fixture_reply(self, request_id, method, params):
        if method != "tools/call" or "progressToken" not in params["_meta"]:
            return super().fixture_reply(request_id, method, params)
        trace = self.headers["traceparent"].split("-")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for progress in range(1, 5):
            self.event({"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": request_id, "progress": progress}})
            if params["_meta"].get("fixture/cancel"):
                self.connection.settimeout(2)
                try:
                    eof = self.connection.recv(1) == b""
                except ConnectionResetError:
                    eof = True
                except socket.timeout:
                    eof = False
                with self.lock:
                    self.observations[request_id] = {"trace_id": trace[1], "parent_span": trace[2],
                                                     "peer_eof": eof, "eof_ns": monotonic_ns(), "sent_events": progress}
                return
        self.event({"jsonrpc": "2.0", "id": request_id, "result": {
            "resultType": "complete", "content": [], "structuredContent": {"total": 42}}})


def observe(port, identity, case):
    kind = case["kind"]
    tool = "documents__search" if kind == "documents" else "operations__add"
    values = {"query": "闸门"} if kind == "documents" else {"left": 13, "right": 29}
    rpc = message("tools/list", identity) if kind == "catalog" else message("tools/call", identity, name=tool, arguments=values)
    if kind in {"stream", "cancel"}:
        rpc["params"]["_meta"].update({"progressToken": identity, "fixture/cancel": kind == "cancel"})
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json", "Mcp-Method": rpc["method"], "MCP-Protocol-Version": VERSION,
               "traceparent": f"00-{case['trace_id']}-1234567890abcdef-01"}
    if kind != "catalog":
        headers["Mcp-Name"] = tool
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("POST", "/mcp", json.dumps(rpc), headers)
        with closing(connection.getresponse()) as response:
            trace = response.getheader("traceparent").split("-")
            assert trace[1] == case["trace_id"]
            wire = {"status": response.status, "protocol": {10: "HTTP/1.0", 11: "HTTP/1.1"}[response.version],
                    "media": response.getheader("Content-Type").split(";")[0], "gateway_span": trace[2]}
            if kind == "cancel":
                wire["body"] = (response.readline() + response.readline()).decode()
                wire["cancel_ns"] = monotonic_ns()
                wire["cancelled_after_first_event"] = True
            else:
                wire["body"] = response.read().decode()
    return wire


def descriptor_snapshot(pid):
    def targets():
        try:
            names = [item.readlink().name for item in Path(f"/proc/{pid}/fd").iterdir()]
        except FileNotFoundError:
            return None
        # Sample only after the metrics connection has closed, leaving the listener.
        return sorted(names) if sum(name.startswith("socket:[") for name in names) == 1 else None
    return wait(targets)


def run(binary, root, output):
    plan = {f"{kind}-{index}": {"trace_id": uuid4().hex, "kind": kind}
            for index in range(2) for kind in ("catalog", "add", "stream", "cancel", "documents")}
    write(output / "plan.json", plan)
    with ExitStack() as stack:
        MeasuredPeer.observations, MeasuredPeer.lock = {}, Lock()
        docs = stack.enter_context(documents_server())
        ops = stack.enter_context(documents_server(MeasuredPeer))
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.batches, receiver.available = [], True
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_TRACE_LOG": str(output / "gateway.jsonl"), "MCPGUARD_OTLP_PORT": str(receiver.server_port),
               "MCPGUARD_OTLP_SPOOL": str(root / "spool.sqlite"), "MCPGUARD_OTLP_SPOOL_PROFILE": "diagnostic"}
        port, pid = stack.enter_context(gateway_process(str(binary), docs, ops, env=env, include_pid=True))
        wait(lambda: metrics(port)["mcpguard_telemetry_spool_database_peak_bytes"] > 0)
        cold = descriptor_snapshot(pid)
        # Include first use in both the workload and the evidence. It can open a wakeup pipe.
        first = "catalog-0"
        wires = {first: observe(port, first, plan[first])}
        wait(lambda: (m := metrics(port))["mcpguard_proxy_finished_total"] == 1 and
             m["mcpguard_telemetry_export_spans_delivered_total"] > 0 and
             m["mcpguard_telemetry_export_spans_delivered_total"] == m["mcpguard_telemetry_spool_generated_spans_total"]
             and all(m[key] == 0 for key in ZERO_AT_DRAIN))
        before = descriptor_snapshot(pid)
        with ThreadPoolExecutor(3) as pool:
            futures = {key: pool.submit(observe, port, key, case) for key, case in plan.items() if key != first}
            wires.update({key: future.result() for key, future in futures.items()})
        write(output / "responses.json", wires)

        def drained():
            current = metrics(port)
            if (len(MeasuredPeer.observations) == 2 and all(current[key] == 0 for key in ZERO_AT_DRAIN)
                    and current["mcpguard_proxy_finished_total"] == len(plan)
                    and current["mcpguard_telemetry_export_spans_delivered_total"] ==
                    current["mcpguard_telemetry_spool_generated_spans_total"]):
                return current
            return None

        final = wait(drained, seconds=6)
        after = descriptor_snapshot(pid)
        write(output / "terminal.json", {"metrics": final, "fd_before": len(before), "fd_after": len(after),
              "descriptors": {"cold": cold, "after_first_catalog": before, "drained": after}})
    write(output / "upstream.json", MeasuredPeer.observations)
    write(output / "collector.json", [span for batch in receiver.batches if batch["accepted"] for span in batch["spans"]])
    write(output / "manifest.json", {"semantic_evidence_version": 2, "gateway_sha256": digest(binary),
        "source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
        "sha256": {item.name: digest(item) for item in output.iterdir()}})
    report = verify(output)
    report["corrupted_copies_rejected"] = check_mutations(output)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="l0-semantic-") as tmp:
        root = Path(tmp)
        output = args.output.resolve() if args.output else root / "results"
        output.mkdir()
        run(args.gateway.resolve(strict=True), root, output)
