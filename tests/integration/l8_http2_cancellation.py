"""Observe a client cancellation while an independent read-only HTTP/2 stream remains active."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from importlib.metadata import version
import json
from pathlib import Path
import select
import shutil
import socketserver
import ssl
import tempfile
from threading import Event
from time import monotonic_ns
from uuid import uuid4

from h2.errors import ErrorCodes
from h2.events import StreamReset

from m1 import gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from p7_subscriptions import parse_event
from s2_principals import ALPHA, BETA, principal, write
from s9_http2 import H2Configuration, H2Connection, RequestReceived, DataReceived, StreamEnded, certificate, serving
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, require_result
from tools.trace_report import read_rows
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


TOOL = "negotiated__search"


def frame(payload):
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


class Multiplexed(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        alpn = self.request.selected_alpn_protocol()
        assert alpn == "h2"
        connection = self.client_address[1]
        self.h2 = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
        self.h2.initiate_connection()
        self.request.sendall(self.h2.data_to_send())
        self.pending = {}
        self.next_final = None
        requests = {}
        self.server.events.append({"type": "connection", "client_port": connection, "alpn": alpn})
        try:
            while True:
                if self.next_final:
                    due, stream = self.next_final
                    remaining = (due - monotonic_ns()) / 1_000_000_000
                    if remaining <= 0:
                        self.next_final = None
                        self.complete(stream)
                        self.request.sendall(self.h2.data_to_send())
                        continue
                    if not self.request.pending() and not select.select([self.request], [], [], remaining)[0]:
                        continue
                data = self.request.recv(16384)
                if not data:
                    break
                for event in self.h2.receive_data(data):
                    if isinstance(event, RequestReceived):
                        headers = dict(event.headers)
                        assert headers[":method"] == "POST" and headers[":path"] == "/mcp"
                        assert "authorization" not in headers
                        requests[event.stream_id] = (headers, bytearray())
                    elif isinstance(event, DataReceived):
                        _, body = requests[event.stream_id]
                        body.extend(event.data)
                        assert len(body) <= 65536
                        self.h2.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, StreamEnded):
                        headers, body = requests.pop(event.stream_id)
                        self.accept(event.stream_id, json.loads(body), headers)
                    elif isinstance(event, StreamReset):
                        self.reset(event)
                self.request.sendall(self.h2.data_to_send())
        finally:
            self.server.events.append({"type": "connection_closed", "client_port": connection,
                                       "pending": list(self.pending), "elapsed_ns": monotonic_ns() - self.server.start})
            self.server.closed.set()

    def record(self, name, stream, **fields):
        self.server.events.append({"type": name, "stream": stream, "client_port": self.client_address[1],
                                   "elapsed_ns": monotonic_ns() - self.server.start, **fields})

    def accept(self, stream, rpc, headers):
        identity = rpc["id"]
        trace, span = headers["traceparent"].split("-")[1:3]
        self.record("request", stream, identity=identity, method=rpc["method"], trace=trace, span=span)
        if rpc["method"] == "tools/list":
            result = {"resultType": "complete", "tools": [{"name": "search", "inputSchema": {"type": "object"}}],
                      "ttlMs": 0, "cacheScope": "private"}
            payload = json.dumps({"jsonrpc": "2.0", "id": identity, "result": result}).encode()
            self.h2.send_headers(stream, [(":status", "200"), ("content-type", "application/json")])
            self.h2.send_data(stream, payload, end_stream=True)
            return
        assert rpc["method"] == "tools/call" and rpc["params"]["name"] == "search"
        assert rpc["params"]["_meta"]["progressToken"] == identity
        self.h2.send_headers(stream, [(":status", "200"), ("content-type", "text/event-stream")])
        self.h2.send_data(stream, frame({"jsonrpc": "2.0", "method": "notifications/progress",
                                       "params": {"progressToken": identity, "progress": 1}}))
        self.pending[stream] = identity
        self.record("progress", stream, identity=identity, in_flight=len(self.pending))
        if identity == "survivor":
            # Complete independently of cancellation traffic. Read any arriving reset while waiting.
            self.next_final = (monotonic_ns() + 350_000_000, stream)
        elif identity == "reuse":
            self.complete(stream)

    def complete(self, stream):
        identity = self.pending.pop(stream)
        result = {"resultType": "complete", "content": [], "structuredContent": {"reply_to": identity}}
        self.h2.send_data(stream, frame({"jsonrpc": "2.0", "id": identity, "result": result}), end_stream=True)
        self.record("completed", stream, identity=identity, in_flight=len(self.pending))

    def reset(self, event):
        cancelled = self.pending.pop(event.stream_id)
        self.record("reset", event.stream_id, identity=cancelled, error_code=int(event.error_code),
                    remote=event.remote_reset, in_flight=len(self.pending))
        assert cancelled == "cancel" and event.remote_reset
        self.server.reset_seen.set()


def open_call(stack, port, identity, token, trace):
    rpc = message("tools/call", identity, name=TOOL, arguments={})
    rpc["params"]["_meta"]["progressToken"] = identity
    conn = stack.enter_context(closing(HTTPConnection("127.0.0.1", port, timeout=4)))
    conn.request("POST", "/mcp", json.dumps(rpc), {"Authorization": "Bearer " + token,
                 "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                 "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": TOOL,
                 "traceparent": f"00-{trace}-1234567890abcdef-01"})
    reply = stack.enter_context(closing(conn.getresponse()))
    assert reply.status == 200 and reply.getheader("Content-Type").startswith("text/event-stream")
    assert reply.getheader("traceparent").split("-")[1] == trace
    first = parse_event(reply)
    assert first["method"] == "notifications/progress" and first["params"]["progressToken"] == identity
    assert first["params"]["progress"] == 1
    return reply


def check_final(reply, identity):
    result = require_result(parse_event(reply), identity)
    assert result["structuredContent"] == {"reply_to": identity}
    assert result["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
    assert parse_event(reply) is None
    return result


def verify(binary, root, output, require_early_reset):
    ca = certificate(root, "multiplex-ca")
    leaf = certificate(root, "multiplex-peer", "IP:127.0.0.1", ca)
    shutil.copyfile(ca[0], output / "fixture-ca.pem")
    shutil.copyfile(leaf[0], output / "fixture-leaf.pem")
    audit, routes, policy = (output / filename for filename in ("audit.jsonl", "routes.json", "policy.json"))
    baseline = root / "pins.sqlite"
    traces = {key: uuid4().hex for key in ("cancel", "survivor", "reuse")}
    with ExitStack() as stack:
        server = stack.enter_context(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Multiplexed))
        server.daemon_threads = True
        server.events, server.reset_seen, server.closed, server.start = [], Event(), Event(), monotonic_ns()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(*leaf)
        tls.set_alpn_protocols(["h2"])
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        stack.enter_context(serving(server))
        write(routes, {"schema_version": 2, "config_version": "multiplex", "upstreams": [
              entry("negotiated", server.server_address[1], {"name": "search", "effect": "READ_ONLY"}, https=True)],
              "authorization": {"authorization_generation": "roles", "principals": [
                  principal("alpha", "first", ALPHA, [TOOL], False), principal("beta", "second", BETA, [TOOL], False)]}})
        write(policy, {"rules": []})
        env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full",
               "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_TRACE_LOG": str(audit),
               "MCPGUARD_UPSTREAM_CA": str(ca[0]), "MCPGUARD_METRICS": "on"}
        try:
            with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
                auth = {"Authorization": "Bearer " + ALPHA}
                assert exchange(port, message("tools/list", "enroll"), auth)[0] == 200
                approval(str(binary), baseline, TOOL, pins(baseline, "@registry/" + TOOL, 0)[1])
                before = resource_sample(pid)
                with ExitStack() as active:
                    with ExitStack() as cancelled:
                        open_call(cancelled, port, "cancel", ALPHA, traces["cancel"])
                        survivor = open_call(active, port, "survivor", BETA, traces["survivor"])
                        concurrent = metrics(port)
                        assert concurrent["mcpguard_upstream_requests"] == 2
                        assert concurrent["mcpguard_proxy_request_contexts"] == 2
                        cancelled_at = monotonic_ns() - server.start
                    early_reset = server.reset_seen.wait(.15)
                    after_cancel = metrics(port)
                    assert after_cancel["mcpguard_proxy_cancelled_total"] == 1
                    assert after_cancel["mcpguard_upstream_requests"] == 1
                    assert after_cancel["mcpguard_proxy_request_contexts"] == 1
                    survived = check_final(survivor, "survivor")
                after_survivor = server.reset_seen.wait(.1)
                with ExitStack() as active:
                    reused = check_final(open_call(active, port, "reuse", BETA, traces["reuse"]), "reuse")
                before_shutdown = server.reset_seen.wait(.2)
                def idle():
                    current = metrics(port)
                    return current if all(current[key] == 0 for key in ZERO_AT_DRAIN) else None

                drained = wait(idle)
                assert drained["mcpguard_proxy_cancelled_total"] == 1
                after = resource_sample(pid)
                assert after["descriptors"] <= before["descriptors"] + 1
                write(output / "metrics.json", {"before": before, "concurrent": concurrent,
                                                "after_cancel": after_cancel, "after": after, "drained": drained})
            assert server.closed.wait(1)
        finally:
            write(output / "peer.json", server.events)
    [connection] = [row for row in server.events if row["type"] == "connection"]
    [eof] = [row for row in server.events if row["type"] == "connection_closed"]
    resets = [row for row in server.events if row["type"] == "reset"]
    assert len(resets) <= 1
    reset = resets[0] if resets else None
    if reset:
        assert reset["elapsed_ns"] >= cancelled_at and not eof["pending"]
    else:
        [cancelled] = [row for row in server.events if row["type"] == "progress" and row["identity"] == "cancel"]
        assert eof["pending"] == [cancelled["stream"]]
    assert [row["identity"] for row in server.events if row["type"] == "completed"] == ["survivor", "reuse"]
    audit_rows = list(read_rows([audit]))
    for identity, trace in traces.items():
        [root_span] = [row for row in audit_rows if row["trace_id"] == trace and row["event"] == "mcp.gateway.receive"]
        children = [row for row in audit_rows if row["trace_id"] == trace and row["event"] == "mcp.upstream.request"]
        assert [row["attributes"]["mcp.method"] for row in children] == ["tools/list", "tools/call"]
        assert all(row["attributes"]["network.protocol.version"] == "2" for row in children)
        [business] = [row for row in server.events if row["type"] == "request" and row["trace"] == trace and row["method"] == "tools/call"]
        assert business["span"] == children[1]["span_id"] and children[1]["parent_span_id"] == root_span["span_id"]
        assert root_span["attributes"]["mcp.client.id"] == ("alpha" if identity == "cancel" else "beta")
        assert children[1]["attributes"]["mcp.transport.result"] == ("cancelled" if identity == "cancel" else "ok")
    report = {"gateway_sha256": digest(binary), "h2_library": version("h2"), "negotiated": connection["alpn"],
              "cancelled_request": traces["cancel"], "client_close_ns": cancelled_at, "observed_reset": reset,
              "reset_within_150ms": early_reset, "reset_observed_after_survivor_before_reuse": after_survivor,
              "reset_observed_before_gateway_shutdown": before_shutdown,
              "reset_code_cancel": reset is not None and reset["error_code"] == ErrorCodes.CANCEL,
              "surviving_result": survived, "reused_connection_result": reused, "outstanding_at_peer_close": eof["pending"]}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))
    if require_early_reset:
        assert early_reset and reset["in_flight"] == 1, "No timely upstream reset observed while the sibling was active"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--require-early-reset", action="store_true")
    args = cli.parse_args()
    args.output.mkdir()
    with tempfile.TemporaryDirectory(prefix="l8-multiplex-") as tmp:
        verify(args.gateway.resolve(strict=True), Path(tmp), args.output, args.require_early_reset)
