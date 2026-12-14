"""Read-only arithmetic MCP fixture."""
import argparse
from http.server import ThreadingHTTPServer

if __package__:
    from .documents import DocumentsHandler, VERSION
else:
    from documents import DocumentsHandler, VERSION


class OperationsHandler(DocumentsHandler):
    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is None:
            return
        with self.trace_mcp(request):
            self.fixture_reply(request["id"], request["method"], request["params"])

    def fixture_reply(self, request_id, method, params):
        if method == "server/discover":
            self.reply(request_id, result={"capabilities": {"tools": {}}, "supportedVersions": [VERSION]})
        elif method == "tools/list":
            self.reply(request_id, result={
                "tools": [{
                    "name": "add", "description": "Add two integers",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"left": {"type": "integer"}, "right": {"type": "integer"}},
                        "required": ["left", "right"], "additionalProperties": False,
                    },
                }],
                "ttlMs": 500,
                "cacheScope": "public",
            })
        elif method == "tools/call":
            args = params.get("arguments", {})
            if (params.get("name") != "add" or self.headers.get("Mcp-Name") != "add"
                    or set(args) != {"left", "right"} or any(type(v) is not int for v in args.values())):
                self.reply(request_id, error={"code": -32602, "message": "Expected two integers"}, status=400)
                return
            with self.trace_tool("add"):
                total = args["left"] + args["right"]
                self.reply(request_id, result={
                    "content": [{"type": "text", "text": str(total)}],
                    "structuredContent": {"total": total},
                })
        else:
            self.reply(request_id, error={"code": -32601, "message": "Method not found"}, status=404)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8789)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), OperationsHandler) as server:
        print(f"operations listening on {server.server_port}", flush=True)
        server.serve_forever()
