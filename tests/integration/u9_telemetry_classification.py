"""Separate OTLP HTTP rejection from an invalid successful reply on real sockets."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from u9_telemetry_backoff import Collector, metrics, start_collector
from agents.deterministic import exchange, message


class Replies(Collector):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/traces" and payload["resourceSpans"]
        response, body = self.server.reply
        self.send_response(response)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def verify(binary):
    with ExitStack() as stack:
        documents = stack.enter_context(documents_server())
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Replies, bind_and_activate=False))
        collector.server_bind()
        collector.reply = (503, b"{}")
        start_collector(collector, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(collector.server_port)}
        port = stack.enter_context(gateway_process(str(binary), documents, env=env))
        def wait_metric(name, stage, prior=0):
            for index in range(45):
                call = message("tools/call", f"{stage}-{index}", name="documents__search", arguments={"query": "闸门"})
                assert exchange(port, call, {"Authorization": "Bearer " + TOKEN})[0] == 200
                snapshot = metrics(port)
                if snapshot[name] > prior:
                    return snapshot[name]
                time.sleep(0.06)
            raise AssertionError((stage, name, snapshot[name]))

        http = wait_metric('mcpguard_telemetry_export_error_total{reason="http"}', "status")
        collector.reply = (200, b"[]")
        reply = wait_metric('mcpguard_telemetry_export_error_total{reason="reply"}', "body")
        collector.reply = (200, b"{}")
        acknowledged = wait_metric("mcpguard_telemetry_export_spans_delivered_total", "recovery")
        assert metrics(port)['mcpguard_telemetry_export_error_total{reason="transport"}'] == 0
        return {"observed_http_failures": http, "observed_reply_failures": reply, "delivery_recovered_spans": acknowledged}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    args = cli.parse_args()
    print(json.dumps(verify(args.gateway.resolve(strict=True))))
