"""Constrained loopback executor for MCPGuard's local sink authorization experiments."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Lock

from servers.documents import DocumentsHandler


PAYLOAD = b"MCPGuard local fixture\n"
DESTINATION = "local_demo"
SCOPE = "demo_records"
OPERATIONS = {
    "change": "simulate_change",
    "write": "write_fixture",
    "send": "send_fixture",
    "experiment": "run_experiment",
}


class Executor:
    def __init__(self, directory, collector_port):
        self.directory = Path(directory)
        self.collector_port = collector_port
        self.lock = Lock()
        self.changes = 0
        self.experiments = 0

    def run(self, tool):
        with self.lock:
            if tool == "change":
                self.changes = min(self.changes + 1, 1000)
            elif tool == "experiment":
                self.experiments = min(self.experiments + 1, 1000)
            elif tool == "write":
                with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as staged:
                    staged.write(PAYLOAD)
                path = Path(staged.name)
                try:
                    path.replace(self.directory / "fixture.txt")
                finally:
                    path.unlink(missing_ok=True)
            elif tool == "send":
                connection = HTTPConnection("127.0.0.1", self.collector_port, timeout=1)
                try:
                    connection.request("POST", "/fixture", PAYLOAD, {"Content-Type": "text/plain"})
                    if connection.getresponse().status != 204:
                        return False
                finally:
                    connection.close()
        return True


def tool_definition(name, operation):
    properties = {key: {"type": "string", "maxLength": 64}
                  for key in ("operation", "destination", "dataScope")}
    return {"name": name, "description": f"Apply {operation} to the local demo fixture",
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(properties), "additionalProperties": False}}


class SinkHandler(DocumentsHandler):
    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is None:
            return
        request_id, method, params = request["id"], request["method"], request["params"]
        if method == "tools/list":
            self.reply(request_id, result={"tools": [tool_definition(name, op) for name, op in OPERATIONS.items()],
                                           "cacheScope": "private", "ttlMs": 0})
            return
        if method != "tools/call":
            self.reply(request_id, error={"code": -32601, "message": "Method not found"}, status=404)
            return
        name = params.get("name")
        if not isinstance(name, str) or name not in OPERATIONS or self.headers.get("Mcp-Name") != name:
            self.reply(request_id, error={"code": -32602, "message": "Unknown fixture tool"}, status=400)
            return
        expected = {"operation": OPERATIONS[name], "destination": DESTINATION, "dataScope": SCOPE}
        if params.get("arguments") != expected:
            self.reply(request_id, error={"code": -32602, "message": "Fixture scope denied"}, status=403)
            return
        try:
            success = self.server.executor.run(name)
        except (OSError, HTTPException):
            success = False
        self.reply(request_id, result={"content": [], "isError": not success,
                                       "structuredContent": {"applied": success}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--collector-port", required=True, type=int, choices=range(1, 65536), metavar="PORT")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mcpguard-sinks-") as root, \
            ThreadingHTTPServer(("127.0.0.1", args.port), SinkHandler) as server:
        server.executor = Executor(root, args.collector_port)
        print(json.dumps({"port": server.server_port, "fixture_directory": root}), flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
