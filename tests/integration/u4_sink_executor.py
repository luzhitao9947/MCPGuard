"""Verify real fixture file changes and loopback delivery through approved sink calls."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
from threading import Thread

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from servers.sinks import DESTINATION, OPERATIONS, PAYLOAD, SCOPE, Executor, SinkHandler
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


class Receiver(BaseHTTPRequestHandler):
    received = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/fixture" or int(self.headers.get("Content-Length", 0)) != len(PAYLOAD):
            self.send_error(400)
            return
        self.received.append(self.rfile.read(len(PAYLOAD)))
        self.send_response(204)
        self.end_headers()


@contextmanager
def run_executor(executor):
    with ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler) as server:
        server.executor = executor
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def scenario(binary, root, upstream, executor):
    config, policy, database = (root / name for name in ("routes.json", "policy.json", "approvals.db"))
    binding = entry("bounded", upstream)
    del binding["tool"]
    publish(config, binding | {"tools": list(OPERATIONS)})
    rules = [{"tool": "bounded__" + name, "operation": operation,
              "destination": DESTINATION, "dataScope": SCOPE, "maxBytes": 128} for name, operation in OPERATIONS.items()]
    policy.write_text(json.dumps({"rules": [], "sinkRules": rules}), encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(config), "MCPGUARD_SECURITY": "full",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database),
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_CLIENT_ID": "isolated_executor"}
    auth = {"Authorization": "Bearer " + TOKEN}
    path = executor.directory / "fixture.txt"

    def call(port, name, destination=DESTINATION):
        args = {"operation": OPERATIONS[name], "destination": destination, "dataScope": SCOPE}
        return exchange(port, message("tools/call", name, name="bounded__" + name, arguments=args), auth)

    with gateway_process(binary, env=env) as port:
        status, result = exchange(port, message("tools/list", "catalog"), auth)
        assert status == 200 and not result["result"]["tools"]
        for name in OPERATIONS:
            tool = "bounded__" + name
            approval(binary, database, tool, pins(database, "@registry/" + tool, 0)[1])
            assert call(port, name, "unauthorized_target")[0] == 403
        assert not path.exists() and not Receiver.received and executor.changes == executor.experiments == 0
        for name in OPERATIONS:
            status, result = call(port, name)
            assert status == 200 and result["result"]["structuredContent"]["applied"], (name, status, result)
        assert path.read_bytes() == PAYLOAD
        assert Receiver.received == [PAYLOAD]
        assert executor.changes == executor.experiments == 1


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, documents_server(Receiver) as collector:
        root = Path(directory)
        sandbox = root / "executor"
        sandbox.mkdir()
        executor = Executor(sandbox, collector)
        with run_executor(executor) as port:
            scenario(sys.argv[1], root, port, executor)
    print("Scoped state, file, loopback delivery, and experiment actions passed")
