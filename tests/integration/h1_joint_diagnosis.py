"""Collect an independent set of real local transport and workflow observations for O5."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
import random
import socket
import subprocess
import sys
from threading import Event
import time
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.diagnosis_eval import evaluate_joint
from tools.trace_report import lifecycle_projection, read_rows
from tools.v2_archive import sha


ROOT = Path(__file__).resolve().parents[2]
SEED = 582768
LABELS = {
    "fanout": [("documents", "transfer_timeout"), ("operations", "upstream_http")],
    "timeout_and_tool_error": [("documents", "transfer_timeout"), ("operations", "tool_error")],
    "refusal_and_stream": [("documents", "connect_failure"), ("operations", "response_interrupted")],
    "partial": [("operations", "upstream_http")],
    "pressure_and_peer": [("documents", "upstream_http"), ("gateway", "pressure")],
    "slow_normal": [],
    "recovery": [("documents", "upstream_http")],
}


class Stimuli:
    modes = {}
    entered, release = Event(), Event()

    def fail(self, request_id):
        mode = self.modes.get((self.service, request_id))
        if mode == "timeout":
            time.sleep(2.3)
            return True
        if mode == "slow":
            time.sleep(0.13)
        if mode == "hold-error":
            self.entered.set()
            assert self.release.wait(3)
        if mode in ("http", "hold-error"):
            self.reply(request_id, status=503, error={"code": -32000, "message": "Synthetic peer unavailable"})
            return True
        if mode == "tool":
            self.reply(request_id, result={"isError": True, "content": [{"type": "text", "text": "Synthetic operation unavailable"}]})
            return True
        if mode == "stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "1024")
            self.end_headers()
            self.wfile.write(b'data: {"jsonrpc":"2.0","method":"notifications/progress",'
                             b'"params":{"progressToken":"local","progress":1}}\n\n')
            return True
        return False


class Documents(Stimuli, DocumentsHandler):
    service = "documents"

    def dispatch(self, request):
        if not self.fail(request["id"]):
            super().dispatch(request)


class Operations(Stimuli, OperationsHandler):
    service = "operations"

    def fixture_reply(self, request_id, method, params):
        if not self.fail(request_id):
            super().fixture_reply(request_id, method, params)


def rpc(port, trace_id, kind, identity, mode=None):
    name = {"documents": "documents__search", "operations": "operations__add"}.get(kind)
    params = {"name": name, "arguments": {"query": "闸门"} if kind == "documents" else {"left": 4, "right": 7}} if name else {}
    call = message("tools/call" if name else "tools/list", identity, **params)
    if mode:
        Stimuli.modes[kind, identity] = mode
    call["params"]["_meta"]["progressToken"] = "local"
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": call["method"],
               "traceparent": f"00-{trace_id}-1234567890abcdef-01"}
    if name:
        headers["Mcp-Name"] = name
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
        connection.request("POST", "/mcp", json.dumps(call), headers)
        reply = connection.getresponse()
        interrupted = False
        try:
            body = reply.read()
        except IncompleteRead as error:
            interrupted, body = True, error.partial
        result = json.loads(body) if body and reply.getheader("Content-Type") == "application/json" else {}
        return {"status": reply.status, "operation": name or call["method"], "reason": reply.getheader("Mcpguard-Reason"),
                "catalog_tools": len(result.get("result", {}).get("tools", [])), "wire_interrupted": interrupted}


def run_case(ports, condition, trace_id):
    def call(kind, mode=None, gateway=0, identity=None):
        return rpc(ports[gateway], trace_id, kind, identity or uuid4().hex, mode)

    if condition in ("fanout", "partial"):
        identity = uuid4().hex
        Stimuli.modes["operations", identity] = "http"
        if condition == "fanout":
            Stimuli.modes["documents", identity] = "timeout"
        row = call("list", identity=identity)
        assert (row["status"], row["catalog_tools"]) == ((504, 0) if condition == "fanout" else (200, 1)), row
        return [row]
    if condition == "pressure_and_peer":
        Stimuli.entered.clear()
        Stimuli.release.clear()
        with ThreadPoolExecutor(1) as pool:
            held = pool.submit(call, "documents", "hold-error", 2)
            try:
                assert Stimuli.entered.wait(2)
                pressure = call("operations", gateway=2)
            finally:
                Stimuli.release.set()
            assert pressure["reason"] == "gateway_global_limit" and held.result()["status"] == 503
            return [held.result(), pressure]
    if condition == "recovery":
        rows = [call("documents", "http"), call("documents")]
        assert [row["status"] for row in rows] == [503, 200]
        return rows
    if condition == "slow_normal":
        row = call("documents", "slow")
        assert row["status"] == 200
        return [row]
    with ThreadPoolExecutor(2) as pool:
        if condition == "refusal_and_stream":
            docs, ops = pool.submit(call, "documents", None, 1), pool.submit(call, "operations", "stream", 1)
            rows = [docs.result(), ops.result()]
            assert rows[0]["status"] == 502 and rows[1]["status"] == 200 and rows[1]["wire_interrupted"], rows
        else:
            docs, ops = pool.submit(call, "documents", "timeout"), pool.submit(call, "operations", "tool")
            rows = [docs.result(), ops.result()]
            assert [row["status"] for row in rows] == [504, 200], rows
        return rows


def capture(binary, output):
    raw = [output / f"wire-{i}.jsonl" for i in range(3)]
    observations, truth = [], []
    rng = random.Random(SEED)
    with ExitStack() as stack:
        docs = stack.enter_context(documents_server(Documents))
        ops = stack.enter_context(documents_server(Operations))
        absent = stack.enter_context(closing(socket.socket()))
        absent.bind(("127.0.0.1", 0))
        ports = [stack.enter_context(gateway_process(str(binary), upstream, ops,
                 env={**env_for("", "off"), "MCPGUARD_TRACE_LOG": str(path), **settings}))
                 for path, upstream, settings in zip(raw, [docs, absent.getsockname()[1], docs],
                 [{}, {}, {"MCPGUARD_MAX_ACTIVE": "1", "MCPGUARD_MAX_QUEUE": "0"}])]
        for _ in range(3):
            conditions = list(LABELS)
            rng.shuffle(conditions)
            for condition in conditions:
                trace_id = uuid4().hex
                responses = run_case(ports, condition, trace_id)
                observations.append({"case": trace_id, "http": {"status": responses[0]["status"], "responses": responses}})
                truth.append({"case": trace_id, "scenario": condition, "labels": LABELS[condition]})
    return lifecycle_projection(read_rows(raw), observations), truth


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def score(output, observations, truth):
    report = {}
    for name, values in (("full", observations), ("without-trace", [{**row, "trace": {}} for row in observations])):
        source = output / f"observed-{name}.json"
        save(source, values)
        report[name] = {}
        for level in ("O3", "O3-v2", "O3-v3", "O5"):
            command = [sys.executable, "-B", "-m", "tools.fault_diagnosis", str(source), "--level", level]
            predictions = json.loads(subprocess.check_output(command, cwd=ROOT, text=True, timeout=10))
            save(output / f"predictions-{name}-{level}.json", predictions)
            report[name][level] = evaluate_joint(predictions, truth)
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    binary, output = args.gateway.resolve(strict=True), args.output.resolve()
    output.mkdir()
    observations, truth = capture(binary, output)
    summary = score(output, observations, truth)
    save(output / "truth.json", truth)
    save(output / "report.json", summary)
    save(output / "manifest.json", {"gateway_sha256": sha(binary), "runner_sha256": sha(Path(__file__)),
        "seed": SEED, "rotations": 3, "source_sha256": {name: sha(ROOT / "tools" / name) for name in
            ("fault_diagnosis.py", "diagnosis_eval.py", "trace_report.py")},
        "sha256": {path.name: sha(path) for path in sorted(output.iterdir()) if path.is_file()}})
    print(json.dumps(summary))
