"""Loopback-only catalog variants for controlled fingerprint verification."""
import argparse
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import stat

from .documents import DocumentsHandler


VARIANTS = {"stable", "description", "schema", "removed"}


def read_variant(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Fixture state must be a regular file")
        data = source.read(65)
    if len(data) > 64:
        raise ValueError("Fixture state exceeds capacity")
    variant = data.decode("ascii").strip()
    if variant not in VARIANTS:
        raise ValueError("Unknown fixture state")
    return variant


def definition(variant):
    length = 8 if variant == "schema" else 32
    title = "Read a revised synthetic observation" if variant == "description" else "Read a synthetic observation"
    return {"name": "inspect", "description": title,
            "inputSchema": {"type": "object", "properties": {"label": {"type": "string", "maxLength": length}},
                            "required": ["label"], "additionalProperties": False}}


class CatalogFixture(DocumentsHandler):
    def dispatch(self, request):
        request_id, method, params = request["id"], request["method"], request["params"]
        try:
            variant = read_variant(self.server.variant_file)
        except (OSError, ValueError):
            self.reply(request_id, error={"code": -32603, "message": "Fixture state unavailable"}, status=503)
            return
        if method == "tools/list":
            tools = [] if variant == "removed" else [definition(variant)]
            self.reply(request_id, result={"tools": tools, "cacheScope": "private", "ttlMs": 0})
            return
        if method != "tools/call" or variant == "removed" or params.get("name") != "inspect" or \
                self.headers.get("Mcp-Name") != "inspect":
            self.reply(request_id, error={"code": -32601, "message": "Fixture tool unavailable"}, status=404)
            return
        arguments = params.get("arguments")
        limit = definition(variant)["inputSchema"]["properties"]["label"]["maxLength"]
        if not isinstance(arguments, dict) or set(arguments) != {"label"} or \
                not isinstance(arguments["label"], str) or len(arguments["label"]) > limit:
            self.reply(request_id, error={"code": -32602, "message": "Fixture input outside schema"}, status=400)
            return
        with self.trace_tool("inspect"):
            value = {"provenance": "synthetic_fixture", "variant": variant}
        self.reply(request_id, result={"content": [], "structuredContent": value})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--variant-file", type=Path, required=True)
    args = parser.parse_args()
    read_variant(args.variant_file)
    with ThreadingHTTPServer(("127.0.0.1", args.port), CatalogFixture) as server:
        server.variant_file = args.variant_file
        print(f"catalog fixture listening on {server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
