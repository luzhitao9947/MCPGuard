"""Evaluate frozen diagnosis against local peer behavior, without gateway fault rules."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
import time
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import TOKEN
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from tools.diagnosis_eval import evaluate
from tools.v2_archive import sha


ROOT = Path(__file__).resolve().parents[2]
CASES = {
    "normal": (200, "healthy", "none"), "slow": (200, "healthy", "none"),
    "refused": (502, "connect_failure", "documents"), "empty": (502, "response_missing", "documents"),
    "short_body": (502, "response_interrupted", "documents"), "waiting": (504, "transfer_timeout", "documents"),
    "http_error": (503, "upstream_http", "documents"), "tool_error": (200, "tool_error", "documents"),
    "policy": (403, "policy", "gateway"),
}


class Peer(DocumentsHandler):
    stimuli = {}

    def dispatch(self, request):
        kind = self.stimuli.get(request["id"]) if request["method"] == "tools/call" else None
        if kind == "empty":
            return
        if kind == "short_body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "512")
            self.end_headers()
            self.wfile.write(b'{"jsonrpc":"2.0"')
            return
        if kind == "waiting":
            time.sleep(2.25)
            return
        if kind == "http_error":
            self.reply(request["id"], error={"code": -32000, "message": "Fixture unavailable"}, status=503)
            return
        if kind == "tool_error":
            self.reply(request["id"], result={"isError": True, "content": [{"type": "text", "text": "Fixture item unavailable"}]})
            return
        if kind == "slow":
            time.sleep(0.14)
        super().dispatch(request)


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def project(raw, http):
    samples = {row["case"]: {**row, "trace": {"upstream": []}} for row in http}
    for row in raw:
        sample = samples.get(row["trace_id"])
        if sample is None:
            continue
        fields = row["attributes"]
        if row["event"] == "mcp.security.inspect" and fields.get("mcp.security.decision") == "DENY":
            sample["trace"]["policy_denied"] = True
        if row["event"] == "mcp.upstream.request":
            sample["trace"]["upstream"].append({"status": fields.get("http.response.status_code", 0),
                "server": fields.get("mcp.upstream.name"), "failed": row["failed"],
                "transport_result": fields.get("mcp.transport.result"), "submitted": fields.get("mcp.transport.submitted"),
                "response_headers": fields.get("mcp.transport.response_headers"),
                "response_body": fields.get("mcp.transport.response_body"),
                "uploaded_bytes": fields.get("mcp.transport.uploaded_bytes", 0),
                "tool_error": fields.get("mcp.upstream.tool_error", False)})
    return list(samples.values())


def collect(binary, root):
    raw_file, refused_file, policy_file = (root / name for name in ("a.jsonl", "b.jsonl", "policy.json"))
    save(policy_file, {"rules": [{"id": "scope_fixture", "scope": "arguments", "action": "DENY", "pattern": "fixture-deny"}]})
    http, truth = [], []
    planned = random.Random(93517)
    with ExitStack() as stack:
        absent = stack.enter_context(closing(socket.socket()))
        absent.bind(("127.0.0.1", 0))
        upstream = stack.enter_context(documents_server(Peer))
        common = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN}
        port = stack.enter_context(gateway_process(binary, upstream, env={**common, "MCPGUARD_TRACE_LOG": str(raw_file),
            "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy_file)}))
        refused = stack.enter_context(gateway_process(binary, absent.getsockname()[1],
            env={**common, "MCPGUARD_TRACE_LOG": str(refused_file)}))
        for _ in range(3):
            conditions = list(CASES)
            planned.shuffle(conditions)
            for kind in conditions:
                identifier = uuid4().hex
                Peer.stimuli[identifier] = kind
                query = "fixture-deny" if kind == "policy" else "闸门"
                rpc = message("tools/call", identifier, name="documents__search", arguments={"query": query})
                started = time.monotonic_ns()
                status, _ = exchange(refused if kind == "refused" else port, rpc,
                    {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{identifier}-1234567890abcdef-01"}, timeout=4)
                expected, label, upstream_name = CASES[kind]
                assert status == expected, (kind, status, expected)
                http.append({"case": identifier, "http": {"status": status, "elapsed_ms": (time.monotonic_ns() - started) / 1e6}})
                truth.append({"case": identifier, "type": label, "location": upstream_name})
    raw = [json.loads(line) for path in (raw_file, refused_file) for line in path.read_text(encoding="utf-8").splitlines()]
    return project(raw, http), truth


def score(root, observations, truth, suffix=""):
    source = root / f"observed{suffix}.json"
    save(source, observations)
    report = {}
    for level in ("O1", "O2", "O3", "O3-v2"):
        predictions = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
            str(source), "--level", level], cwd=ROOT, text=True, timeout=10))
        save(root / f"predictions-{level}{suffix}.json", predictions)
        report[level] = evaluate(predictions, truth, coverage=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root, binary = args.output.resolve(), args.gateway.resolve(strict=True)
    root.mkdir()
    observations, truth = collect(str(binary), root)
    original = score(root, observations, truth)
    masked = [{**row, "trace": {}} for row in observations]
    report = {"observed": original, "without_trace": score(root, masked, truth, "-without-trace")}
    save(root / "truth.json", truth)
    save(root / "report.json", report)
    save(root / "manifest.json", {"classifier_sha256": sha(ROOT / "tools/fault_diagnosis.py"),
        "gateway_sha256": sha(binary), "runner_sha256": sha(Path(__file__)), "rotations": 3, "seed": 93517,
        "sha256": {path.name: sha(path) for path in sorted(root.iterdir()) if path.is_file()}})
    print(json.dumps(report))


if __name__ == "__main__":
    main()
