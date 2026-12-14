"""Check diagnosis when a real catalog request fans out into overlapping failures."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import random
import socket
import time
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from u9_unknown_transport import project, save, score
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.v2_archive import sha


class CatalogPeer(DocumentsHandler):
    truncated = set()

    def dispatch(self, request):
        if request["method"] != "tools/list" or request["id"] not in self.truncated:
            return super().dispatch(request)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "300")
        self.end_headers()
        self.wfile.write(b'{"jsonrpc":"2.0"')


def capture(binary, root):
    raw_paths = [root / "a.jsonl", root / "b.jsonl"]
    conditions = {"healthy": (200, 2, "healthy", "none"), "missing": (200, 1, "connect_failure", "operations"),
                  "compound": (502, 0, "compound_failure", "multiple")}
    rng = random.Random(26813)
    http, truth = [], []
    with ExitStack() as stack:
        documents = stack.enter_context(documents_server(CatalogPeer))
        operations = stack.enter_context(documents_server(OperationsHandler))
        reserve = stack.enter_context(closing(socket.socket()))
        reserve.bind(("127.0.0.1", 0))
        ports = [stack.enter_context(gateway_process(str(binary), documents, upstream,
                 env={**env_for("", "off"), "MCPGUARD_TRACE_LOG": str(trace)}))
                 for upstream, trace in zip((operations, reserve.getsockname()[1]), raw_paths)]
        for _ in range(3):
            order = list(conditions)
            rng.shuffle(order)
            for name in order:
                case = uuid4().hex
                if name == "compound":
                    CatalogPeer.truncated.add(case)
                expected, tools, kind, location = conditions[name]
                started = time.monotonic_ns()
                status, reply = exchange(ports[int(name != "healthy")], message("tools/list", case),
                                         {"traceparent": f"00-{case}-1234567890abcdef-01"})
                seen_tools = len(reply.get("result", {}).get("tools", []))
                assert (status, seen_tools) == (expected, tools), (name, status, seen_tools)
                http.append({"case": case, "http": {"status": status, "catalog_tools": seen_tools,
                                                   "elapsed_ms": (time.monotonic_ns() - started) / 1e6}})
                truth.append({"case": case, "type": kind, "location": location})
    spans = [json.loads(line) for trace in raw_paths for line in trace.read_text(encoding="utf-8").splitlines()]
    observed = project(spans, http)
    for profile, label in zip(observed, truth):
        failures = [branch for branch in profile["trace"]["upstream"] if branch["failed"]]
        if label["type"] == "compound_failure":
            assert {branch["transport_result"] for branch in failures} == {"partial_response", "connect_failed"}, failures
    return observed, truth


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    binary, output = args.gateway.resolve(strict=True), args.output.resolve()
    output.mkdir()
    observations, truth = capture(binary, output)
    report = score(output, observations, truth)
    current = json.loads((output / "predictions-O3-v2.json").read_text(encoding="utf-8"))
    comparison = list(zip(current, truth))
    report["O3-v2"]["compound_abstentions"] = sum(guess["type"] == "unknown" and label["type"] == "compound_failure"
                                                 for guess, label in comparison)
    report["O3-v2"]["partial_catalog_localized"] = sum(guess["location"] == label["location"] and label["type"] == "connect_failure"
                                                      for guess, label in comparison)
    save(output / "truth.json", truth)
    save(output / "report.json", report)
    save(output / "manifest.json", {"runner_sha256": sha(Path(__file__)), "gateway_sha256": sha(binary), "seed": 26813,
         "sha256": {path.name: sha(path) for path in sorted(output.iterdir()) if path.is_file()}})
    print(json.dumps(report))
