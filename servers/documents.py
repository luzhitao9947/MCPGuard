"""Loopback-only MCP fixture with a deterministic, read-only catalog."""
import argparse
from contextlib import contextmanager
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__:
    from .telemetry import parse, span
else:
    from telemetry import parse, span

VERSION = "2026-07-28"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
SERVER_KEY = "io.modelcontextprotocol/serverInfo"

DOCUMENTS = (
    {"id": "DOC-001", "title": "闸门巡检记录"},
    {"id": "DOC-002", "title": "季度水位观测"},
)


class DocumentsHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, request_id, *, result=None, error=None, status=200):
        trace = getattr(self, "_trace", None)
        if trace:
            trace.attributes["http.response.status_code"] = status
            trace.failed = error is not None or status >= 400 or bool(result and result.get("isError"))
        response = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            response["error"] = error
        else:
            result["resultType"] = "complete"
            result["_meta"] = {SERVER_KEY: {"name": "documents", "version": "0.1.0"}}
            response["result"] = result
        payload = json.dumps(response, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def read_mcp_request(self):
        if self.headers.get("Authorization") is not None:
            self.send_error(403)
            return
        body_length = int(self.headers.get("Content-Length", 0))
        if not 0 < body_length <= 65536:
            self.send_error(400)
            return
        try:
            request = json.loads(self.rfile.read(body_length))
            request_id = request["id"]
            method = request["method"]
            params = request["params"]
            metadata = params["_meta"]
        except (ValueError, KeyError, TypeError):
            self.send_error(400)
            return
        if (self.headers.get("MCP-Protocol-Version") != VERSION
                or metadata.get(VERSION_KEY) != VERSION
                or self.headers.get("Mcp-Method") != method):
            self.reply(request_id, error={"code": -32020, "message": "Header mismatch"}, status=400)
            return None
        return request

    def do_POST(self):
        if self.path != "/mcp":
            self.send_error(404)
            return
        request = self.read_mcp_request()
        if request is None:
            return
        with self.trace_mcp(request):
            self.dispatch(request)

    @contextmanager
    def trace_mcp(self, request):
        http = self.headers.get("traceparent")
        meta = request["params"]["_meta"].get("traceparent")
        parent = http if parse(http) else meta
        with span("mcp.server.receive", parent, **{"mcp.method": request["method"],
                  "mcp.trace.carriers_match": bool(http and http == meta)}) as trace:
            self._trace = trace
            try:
                yield trace
            finally:
                self._trace = None

    def trace_tool(self, name):
        trace = getattr(self, "_trace", None)
        return span("mcp.tool.execute", trace.carrier() if trace else None, **{"mcp.tool.name": name})

    def dispatch(self, request):
        request_id, method, params = request["id"], request["method"], request["params"]
        if method == "server/discover":
            self.reply(request_id, result={"capabilities": {"tools": {}}, "supportedVersions": [VERSION]})
        elif method == "tools/list":
            self.reply(request_id, result={
                "tools": [{
                    "name": "search", "description": "Search the local synthetic document set",
                    "inputSchema": {
                        "type": "object", "properties": {"query": {"type": "string", "maxLength": 120}},
                        "required": ["query"], "additionalProperties": False,
                    },
                }],
                "ttlMs": 1000,
                "cacheScope": "private",
            })
        elif method == "tools/call":
            args = params.get("arguments", {})
            query = args.get("query")
            if (params.get("name") != "search" or self.headers.get("Mcp-Name") != "search"
                    or set(args) != {"query"} or not isinstance(query, str) or not 0 < len(query) <= 120):
                self.reply(request_id, error={"code": -32602, "message": "Expected a document query"}, status=400)
                return
            with self.trace_tool("search"):
                hits = [doc for doc in DOCUMENTS if query in doc["title"]]
                self.reply(request_id, result={
                    "content": [{"type": "text", "text": json.dumps(hits, ensure_ascii=False)}],
                    "structuredContent": {"hits": hits},
                })
        else:
            self.reply(request_id, error={"code": -32601, "message": "Method not found"}, status=404)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), DocumentsHandler) as server:
        print(f"documents listening on {server.server_port}", flush=True)
        server.serve_forever()
