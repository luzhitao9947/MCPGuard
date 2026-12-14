"""Blindly score frozen O7 on live authorization changes paired with OTLP refusal."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Event
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l4_metered import score
from m4 import env_for
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from servers.documents import DocumentsHandler
from tools.o7_spool import EVENTS, FIELDS
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN, finish, request
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import Collector, metrics, start_collector


class Peer(DocumentsHandler):
    def dispatch(self, rpc):
        if rpc["method"] != "tools/call":
            return super().dispatch(rpc)
        trace = rpc["id"]
        self.calls.append({"trace": trace, "port": self.server.server_port, "entered_ns": monotonic_ns()})
        if trace in self.holds:
            self.holds[trace].set()
            assert self.release.wait(6)
        try:
            super().dispatch(rpc)
        except (BrokenPipeError, ConnectionResetError):
            assert trace in self.holds


class Receiver(Collector):
    def do_POST(self):
        size = int(self.headers["Content-Length"])
        blob = json.loads(self.rfile.read(size))
        spans = blob["resourceSpans"][0]["scopeSpans"][0]["spans"]
        trace, = {span["traceId"] for span in spans}
        assert self.path == "/v1/traces"
        status = 503 if trace in self.server.refuse else 200
        self.server.posts.append({"trace": trace, "status": status, "bytes": size, "spans": spans})
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def collect(binary, native, out, design, profile, plan, blocks):
    tools = ["svc__search", "aux__search"]
    routes, candidate, revoked, policy, baseline = (native / key for key in
        ("routes.json", "candidate.json", "revoked.json", "policy.json", "pins.sqlite"))
    write(policy, {"rules": []})
    write(revoked, tools[:1])
    Peer.calls, Peer.release = [], Event()
    Peer.holds = {trace: Event() for trace in blocks[0]}
    enrollment = uuid4().hex
    frames = []
    with ExitStack() as stack:
        svc, aux = (stack.enter_context(documents_server(Peer)) for _ in tools)
        initial = {"schema_version": 2, "config_version": "first", "authorization": {
            "authorization_generation": "first-auth", "principals": [
                principal("actor", "tenant-a", ALPHA, tools, False),
                principal("peer", "tenant-b", BETA, tools, False)]},
            "upstreams": [entry("svc", svc, max_active=2), entry("aux", aux)]}
        write(routes, initial)
        rotated = deepcopy(initial)
        rotated["config_version"] = "second"
        rotated["authorization"]["authorization_generation"] = "second-auth"
        rotated["authorization"]["principals"][0] = {
            **principal("actor", "tenant-a", ROTATED, tools, False), "credential_generation": 3}
        write(candidate, rotated)
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.posts = []
        receiver.refuse = {trace for trace, (_, status) in plan.items() if status == 503}
        start_collector(receiver, stack)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            admin = sock.getsockname()[1]
        env = {**env_for("", "off"), **design["settings"], "MCPGUARD_SECURITY": "full",
               "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on", "MCPGUARD_POLICY": str(policy),
               "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_ADMIN_PORT": str(admin),
               "MCPGUARD_ADMIN_TOKEN": ADMIN, "MCPGUARD_ROUTE_CONFIG": str(routes),
               "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_REVOKE": str(revoked),
               "MCPGUARD_ROUTE_STATE": str(native / "state.sqlite"), "MCPGUARD_TRACE_LOG": str(out / "audit.jsonl"),
               "MCPGUARD_OTLP_SPOOL": str(native / "spool.sqlite"), "MCPGUARD_OTLP_SPOOL_PROFILE": profile,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port)}
        with gateway_process(str(binary), env=env) as port:
            def rpc(trace, token, method, **params):
                return exchange(port, message(method, trace, **params), {"Authorization": "Bearer " + token,
                                "traceparent": f"00-{trace}-1234567890abcdef-01"})

            def call(trace):
                case = plan[trace][0]
                token = ROTATED if case == "replacement_credential" else BETA if trace in blocks[2] else ALPHA
                tool = tools[1] if case == "other_tool" else tools[0]
                frame = {"trace": trace, "started_ns": monotonic_ns(), "tool": tool}
                status, body = rpc(trace, token, "tools/call", name=tool, arguments={"query": "闸门"})
                frame.update(finished_ns=monotonic_ns(), status=status)
                if case == "expired_credential":
                    assert status == 401
                else:
                    assert body["id"] == trace and body["jsonrpc"] == "2.0"
                    if case in ("inflight_rotation", "tool_revocation"):
                        assert status == 403
                        frame["reason"] = body["error"]["data"]["reason"]
                        assert frame["reason"] == ("tool_revoked" if case == "tool_revocation"
                                                   else "principal_authorization_revoked")
                    else:
                        assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
                        frame["hit"] = "DOC-001"
                return frame

            assert rpc(enrollment, ALPHA, "tools/list")[0] == 200
            for tool in tools:
                approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])
            status, before = request(admin, "/state")
            assert status == 200 and before["authorization_generation"] == "first-auth"
            with ThreadPoolExecutor(2) as pool:
                held = [pool.submit(call, trace) for trace in blocks[0]]
                try:
                    assert all(event.wait(2) for event in Peer.holds.values())
                    assert all(not task.done() for task in held)
                    rotation_ns = monotonic_ns()
                    after = finish(admin, "/reload", "published")
                    assert after["authorization_generation"] == "second-auth"
                    assert after["config_sha256"] != before["config_sha256"] and after["revoked_tools"] == 0
                    frames.extend(task.result(3) for task in held)
                finally:
                    Peer.release.set()
            frames.extend(call(trace) for trace in blocks[1])
            revocation_ns = monotonic_ns()
            final = finish(admin, "/revoke", "published")
            assert final["revocation_generation"] != after["revocation_generation"] and final["revoked_tools"] == 1
            assert final["authorization_generation"] == after["authorization_generation"]
            frames.extend(call(trace) for trace in blocks[2])
            write(out / "events.json", {"enrollment": enrollment, "calls": frames, "peer": Peer.calls,
                  "before": before, "reload_ns": rotation_ns, "rotated": after, "revoke_ns": revocation_ns,
                  "revoked": final})

            def drained():
                gauges = metrics(port)
                if len(receiver.posts) == len(plan) + 1 and not any(gauges[key] for key in ZERO_AT_DRAIN):
                    if gauges["mcpguard_telemetry_spool_unknown_batches_total"] == len(receiver.refuse):
                        return gauges

            try:
                wait(drained, seconds=18)
            finally:
                terminal = metrics(port)
                write(out / "terminal.json", terminal)
                write(out / "receipts.json", receiver.posts)


def reconcile(out, plan, ids):
    events = json.loads((out / "events.json").read_text())
    terminal = json.loads((out / "terminal.json").read_text())
    posts = json.loads((out / "receipts.json").read_text())
    enrollment = events["enrollment"]
    before, rotated, final = (events[key] for key in ("before", "rotated", "revoked"))
    assert before["authorization_generation"] != rotated["authorization_generation"] == final["authorization_generation"]
    assert before["revocation_generation"] == rotated["revocation_generation"] != final["revocation_generation"]
    assert rotated["result"] == final["result"] == "published"
    assert before["revoked_tools"] == rotated["revoked_tools"] == 0 and final["revoked_tools"] == 1
    ports = {up["id"]: up["port"] for up in before["upstreams"]}
    svc, aux = ports["svc"], ports["aux"]
    assert enrollment not in plan and [frame["trace"] for frame in events["calls"]] == ids
    for frame in events["calls"]:
        case = plan[frame["trace"]][0]
        assert frame["tool"] == ("aux__search" if case == "other_tool" else "svc__search")
        if case == "inflight_rotation":
            assert frame["started_ns"] < events["reload_ns"] <= frame["finished_ns"]
            assert frame["status"] == 403 and frame["reason"] == "principal_authorization_revoked"
        elif case == "tool_revocation":
            assert frame["started_ns"] >= events["revoke_ns"]
            assert frame["status"] == 403 and frame["reason"] == "tool_revoked"
        elif case == "expired_credential":
            assert frame["status"] == 401
        else:
            assert frame["status"] == 200 and frame["hit"] == "DOC-001"
    assert Counter((peer["trace"], peer["port"]) for peer in events["peer"]) == Counter(
        (trace, aux if case == "other_tool" else svc) for trace, (case, _) in plan.items()
        if case in ("replacement_credential", "other_tool", "inflight_rotation"))
    assert Counter((p["trace"], p["status"]) for p in posts) == Counter(
        [(enrollment, 200)] + [(trace, status) for trace, (_, status) in plan.items()])
    assert all({span["traceId"] for span in p["spans"]} == {p["trace"]} for p in posts)
    posted = [(span["traceId"], span["spanId"]) for p in posts for span in p["spans"]]
    audit = [(row["trace_id"], row["span_id"]) for row in read_rows([out / "audit.jsonl"])]
    assert len(set(posted)) == len(posted) and sorted(posted) == sorted(audit)
    assert not any(terminal[key] for key in ZERO_AT_DRAIN)
    assert terminal["mcpguard_telemetry_spool_unknown_batches_total"] == sum(p["status"] == 503 for p in posts)
    refused = sum(len(p["spans"]) for p in posts if p["status"] == 503)
    assert refused == terminal["mcpguard_telemetry_failed_batch_spans_total"]
    assert len(posted) - refused == terminal["mcpguard_telemetry_export_spans_delivered_total"]
    assert sum(p["bytes"] for p in posts) == terminal["mcpguard_telemetry_spool_export_body_bytes_total"]
    return [p for p in posts if p["trace"] != enrollment]


def classify(isolated, out, posts, random):
    groups = []
    for post in posts:
        if post["status"] != 200:
            continue
        rows = []
        for span in post["spans"]:
            if span["name"] not in EVENTS:
                continue
            row = {key: span[key] for key in ("traceId", "spanId", "parentSpanId", "name") if key in span}
            row["status"] = {"code": span["status"]["code"]}
            row["attributes"] = [attr for attr in span.get("attributes", []) if attr["key"] in FIELDS and
                (attr["key"] != "mcp.security.reason" or attr["value"].get("stringValue") == "invalid_token")]
            rows.append(row)
        groups.append({"accepted": True, "spans": rows})
    random.shuffle(groups)
    path = isolated / (uuid4().hex + ".json")
    write(path, groups)
    data = path.read_text(encoding="utf-8")
    assert not any(key in data for key in ("principal_authorization_revoked", "tool_revoked", "generation",
                                          "tenant", "actor", ALPHA, BETA, ROTATED, ADMIN, TOKEN))
    assert {s["traceId"] for g in groups for s in g["spans"]} == {p["trace"] for p in posts if p["status"] == 200}
    start = monotonic_ns()
    result = subprocess.check_output([sys.executable, "-B", "-m", "tools.o7_spool", path.name],
                                     cwd=isolated, env={}, text=True, timeout=10)
    elapsed = monotonic_ns() - start
    shutil.move(path, out / "blind.json")
    predictions = json.loads(result)
    write(out / "predictions.json", predictions)
    return predictions, elapsed


def evaluate(predictions, truth):
    result = score(predictions, truth)
    return {**result, "exact_match": result["exact"] / len(truth), "missing_output": len(truth) - len(predictions),
            "explicit_abstain": sum(p["status"] == "ABSTAIN" for p in predictions),
            "false_healthy": sum(p["status"] == "HEALTHY" and bool(truth[p["trace_id"]]) for p in predictions)}


def run(binary, design_dir, out, native, collected=None):
    spec = design_dir / "preregistered.json"
    design = json.loads(spec.read_text(encoding="utf-8"))
    commit = json.loads((design_dir / "commitment.json").read_text(encoding="utf-8-sig"))
    assert digest(binary) == commit["gateway_sha256"] and digest(spec) == commit["design_sha256"]
    isolated = native / uuid4().hex
    (isolated / "tools").mkdir(parents=True)
    (isolated / "tools/__init__.py").touch()
    for filename, key in (("o7_spool", "o7"), ("fault_diagnosis", "rules"), ("trace_report", "trace_report")):
        path = Path(__file__).resolve().parents[2] / "tools" / (filename + ".py")
        assert digest(path) == commit[key + "_sha256"]
        shutil.copyfile(path, isolated / "tools" / path.name)
    random = Random(design["seed"])
    pairs = [(case, status) for case in design["cases"] for status in (200, 503)]
    blocks = [[pair for pair in pairs if pair[0] in names] for names in
              (("inflight_rotation",), ("expired_credential", "replacement_credential"), ("tool_revocation", "other_tool"))]
    for block in blocks:
        random.shuffle(block)
    order = [pair for block in blocks for pair in block]
    if collected:
        # Recover the original opaque IDs by submission order alone. Never use diagnoses to infer assignments.
        events = json.loads((collected / design["arms"][0] / "events.json").read_text())
        ids = [row["trace"] for row in events["calls"]]
    else:
        ids = [uuid4().hex for _ in order]
    plan = dict(zip(ids, order, strict=True))
    assert len(plan) == len(pairs)
    traces = {pair: trace for trace, pair in plan.items()}
    blocks = [[traces[pair] for pair in block] for block in blocks]
    truth = {trace: design["cases"][case] for trace, (case, _) in plan.items()}
    report = {}
    for profile in design["arms"]:
        (out / profile).mkdir()
        (native / profile).mkdir()
        if collected:
            for file in ("audit.jsonl", "terminal.json", "events.json", "receipts.json"):
                shutil.copyfile(collected / profile / file, out / profile / file)
        else:
            collect(binary, native / profile, out / profile, design, profile, plan, blocks)
        posts = reconcile(out / profile, plan, ids)
        predictions, elapsed = classify(isolated, out / profile, posts, random)
        assert {p["trace_id"] for p in predictions} <= {p["trace"] for p in posts if p["status"] == 200}
        report[profile] = {"all": evaluate(predictions, truth), "cli_ns": elapsed,
                           "offered_body_bytes": sum(p["bytes"] for p in posts)}
        for status in (200, 503):
            subset = {p["trace"]: truth[p["trace"]] for p in posts if p["status"] == status}
            stats = evaluate([p for p in predictions if p["trace_id"] in subset], subset)
            stats["body_bytes"] = sum(p["bytes"] for p in posts if p["status"] == status)
            stats["spans"] = sum(len(p["spans"]) for p in posts if p["status"] == status)
            report[profile][str(status)] = stats
    write(out / "truth.json", {"plan": plan, "blocks": blocks, "labels": truth})
    write(out / "report.json", report)
    write(out / "manifest.json", {**commit, "runner_sha256": digest(Path(__file__)), "offline": bool(collected),
          "sha256": {str(item.relative_to(out)): digest(item) for item in out.rglob("*") if item.is_file()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("design", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--collected", type=Path, help="Only score the two previously collected arms")
    args = parser.parse_args()
    args.output.mkdir()
    with tempfile.TemporaryDirectory(prefix="l4-revoke-") as directory:
        run(args.gateway.resolve(strict=True), args.design.resolve(strict=True), args.output.resolve(),
            Path(directory), args.collected)
