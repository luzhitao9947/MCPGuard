"""Check OTLP acknowledgements against collector-side receipt on real sockets."""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import socket
import sys
from threading import Event
import time
from uuid import uuid4

from h2_telemetry_retention import Peer, wait
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message

PREFIX = "mcpguard_telemetry_"
DELIVERED = PREFIX + "export_spans_delivered_total"
UNCONFIRMED = PREFIX + "failed_batch_spans_total"
REPLY_ERROR = PREFIX + 'export_error_total{reason="reply"}'
TRANSPORT_ERROR = PREFIX + 'export_error_total{reason="transport"}'


class Acknowledgements(Collector):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        spans = envelope["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert self.path == "/v1/traces" and spans
        index = len(self.server.batches)
        kind = self.server.kind if index == self.server.special_index else "full"
        expected = len(spans)
        body = {}
        if kind == "warning":
            body = {"partialSuccess": {"rejectedSpans": "0", "errorMessage": "Controlled warning"}}
        elif kind == "partial":
            assert len(spans) > 1, "Need both accepted and rejected spans"
            body, expected = {"partialSuccess": {"rejectedSpans": "1"}}, len(spans) - 1
        elif kind == "bad-count":
            body, expected = {"partialSuccess": {"rejectedSpans": "unknown"}}, 0
        elif kind == "out-of-range":
            body, expected = {"partialSuccess": {"rejectedSpans": len(spans) + 1}}, 0
        elif kind == "bad-container":
            body, expected = {"partialSuccess": []}, 0
        elif kind in ("lost-ack", "lost-ack-keepalive"):
            expected = 0
        self.server.batches.append({"kind": kind, "confirmed": expected, "client_port": self.client_address[1],
            "ids": [[span["traceId"], span["spanId"]] for span in spans]})
        if kind in ("lost-ack", "lost-ack-keepalive"):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_WR)
            return
        if index == 0 and self.server.special_index:
            self.server.release_first.wait(timeout=0.35)
        payload = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def verify(binary, upstream, kind):
    with ExitStack() as stack:
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Acknowledgements, bind_and_activate=False))
        collector.server_bind()
        collector.kind, collector.batches = kind, []
        collector.special_index = int(kind in ("partial", "lost-ack-keepalive"))
        collector.release_first = Event()
        start_collector(collector, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_RETENTION": "fault-trace"}
        port = stack.enter_context(gateway_process(binary, upstream, env=env))

        def call():
            trace_id = uuid4().hex
            status, _ = exchange(port, message("tools/call", trace_id, name="documents__search",
                arguments={"query": "fixture-busy"}),
                {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{trace_id}-1234567890abcdef-01"})
            assert status == 503

        call()
        wait(lambda: collector.batches)
        if kind == "partial":
            call()
        collector.release_first.set()
        time.sleep(0.25)
        call()

        def settled():
            health = metrics(port)
            # The pattern-free local call emits four sampled gateway spans.
            expected = 4 * (2 + int(kind == "partial"))
            sent = health[DELIVERED] + health[UNCONFIRMED]
            dropped = health[PREFIX + "backoff_spans_dropped_total"]
            if (sent + dropped == expected and not health[PREFIX + "critical_pending"] and
                    any(batch["kind"] == kind for batch in collector.batches) and
                    any(batch["kind"] == "full" for batch in collector.batches)):
                return health

        result = wait(settled)
    ids = [tuple(identity) for batch in collector.batches for identity in batch["ids"]]
    expected = sum(batch["confirmed"] for batch in collector.batches)
    reported = {metric: result[metric] for metric in (DELIVERED, UNCONFIRMED, REPLY_ERROR, TRANSPORT_ERROR)}
    assert len(ids) == len(set(ids)), (kind, collector.batches)
    assert (result[DELIVERED], result[UNCONFIRMED]) == (expected, len(ids) - expected), (kind, collector.batches, reported)
    assert result[REPLY_ERROR] == int(kind in ("partial", "bad-count", "out-of-range", "bad-container")), (kind, reported)
    assert result[TRANSPORT_ERROR] == int(kind in ("lost-ack", "lost-ack-keepalive")), (kind, reported)
    return {"case": kind, "batches": collector.batches, "metrics": reported}


if __name__ == "__main__":
    with documents_server(Peer) as upstream:
        cases = ("warning", "partial", "bad-count", "out-of-range", "bad-container", "lost-ack", "lost-ack-keepalive")
        for kind in sys.argv[2:] or cases:
            print(json.dumps(verify(sys.argv[1], upstream, kind)), flush=True)
