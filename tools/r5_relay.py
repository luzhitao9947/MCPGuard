"""Replay a closed validation window through two metered loopback HTTP receivers."""
import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic_ns, process_time_ns, sleep

from tools.r5_development import digest, score
from tools.r5_sampling import select


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "results/r5-validation-design-20261214/protocol.json"
DIAGNOSTIC = ("mcp.upstream.name", "mcp.transport.result", "mcp.transport.phase", "http.response.status_code",
              "mcp.error.code", "mcp.security.decision", "mcp.security.reason", "mcp.response.commit",
              "mcp.response.termination", "mcp.tool.outcome", "mcp.transport.submitted",
              "mcp.transport.response_headers", "mcp.transport.response_body", "mcp.upstream.tool_error",
              "mcpguard.instance.id")
FAILURE = ("mcp.upstream.name", "mcp.transport.result", "mcp.transport.submitted", "mcp.transport.response_headers",
           "http.response.status_code", "mcp.upstream.tool_error", "mcp.transport.uploaded_bytes", "mcp.transport.phase")
TERMINAL = ("http.response.status_code", "mcp.response.commit", "mcp.response.termination",
            "mcp.tool.outcome", "mcpguard.instance.id")
SECURITY = ("mcp.security.decision", "mcp.security.reason", "mcp.upstream.name")


def encode(data):
    # Match JSON_C_TO_STRING_PLAIN including escaped slashes.
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("/", "\\/").encode()


def project(span, arm):
    if arm not in ("D", "E", "E+", "F", "G"):
        return span
    slim = {k: v for k, v in span.items() if k != "attributes"}
    name, error = span["name"], span["status"]["code"] == 2
    upstream = name == "mcp.upstream.request"
    keys = ()
    if arm == "G":
        if upstream:
            keys = FAILURE if error else FAILURE[:2]
        elif name == "mcp.gateway.receive":
            keys = TERMINAL
        elif error and name in ("mcp.security.inspect", "mcp.security.sink"):
            keys = SECURITY
    elif arm in ("E", "E+", "F"):
        keys = DIAGNOSTIC + (("mcp.transport.uploaded_bytes",) if arm == "E+" and upstream and error else ())
    attrs = {item["key"]: item for item in span.get("attributes", [])}
    for key in keys:
        if key in attrs:
            trial = {**slim, "attributes": [*slim.get("attributes", []), attrs[key]]}
            if len(encode(trial)) > 1024:
                break
            slim = trial
    return slim


def packet(spans):
    return encode({"resourceSpans": [{"resource": {"attributes": [
        {"key": "service.name", "value": {"stringValue": "mcpguard"}}]},
        "scopeSpans": [{"scope": {"name": "mcpguard.trace"}, "spans": spans}]}]})


def decode(body):
    return json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]


def critical(span):
    return span["status"]["code"] == 2 or any(
        (a["key"] == "mcp.security.decision" and a["value"].get("stringValue") == "DENY") or
        (a["key"] == "fault.injected" and a["value"].get("boolValue") is True) for a in span.get("attributes", []))


def fits(groups, *, first, span):
    for body in groups:
        count = len(decode(body))
        if len(body) <= first and count <= span:
            first -= len(body)
            span -= count
            yield body


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        assert self.path == "/v1/traces" and 0 < size <= 1048576 and len(self.server.received) < 128
        body = self.rfile.read(size)
        trace, = {s["traceId"] for s in decode(body)}
        status = 503 if trace in self.server.reject else 200
        self.server.received.append((trace, status, body))
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def send(bodies, limit, reject=()):
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.received, server.reject = [], reject
        worker = Thread(target=server.serve_forever, args=(.005,), daemon=True)
        worker.start()
        try:
            for index, body in enumerate(bodies):
                if len(body) > limit:
                    raise ValueError("attempted over-budget send")
                limit -= len(body)
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                    client.request("POST", "/v1/traces", body, {"Content-Type": "application/json"})
                    response = client.getresponse()
                    assert response.read() == b"{}"
                    assert server.received[index][1:] == (response.status, body)
                sleep(.002)
        finally:
            server.shutdown()
            worker.join()
    return server.received


def store(path, chunks, cap):
    with path.open("xb") as stream:
        for chunk in chunks:
            if stream.tell() + len(chunk) <= cap:
                assert stream.write(chunk) == len(chunk)
        stream.flush()
        os.fsync(stream.fileno())
    size = path.stat()
    allocated = size.st_blocks * 512
    assert size.st_size <= cap and allocated <= cap
    return {"bytes": size.st_size, "allocated": allocated, "sha256": digest(path)}


def recover(path):
    result = []
    with path.open("rb") as stream:
        while header := stream.read(4):
            length = int.from_bytes(header, "big")
            if len(header) != 4 or not 0 < length <= 1048576:
                raise ValueError("invalid stored length")
            body = stream.read(length)
            if len(body) != length:
                raise ValueError("truncated stored group")
            result.append({"accepted": True, "spans": decode(body), "bytes": length, "body": body})
    return result


def receipts(wire):
    return [{"trace": trace, "http": status, "sha256": sha256(body).hexdigest(),
             "bytes": len(body), "spans": len(decode(body))} for trace, status, body in wire]


def observations(source, warm):
    batches = json.loads((source / "capture.json").read_text())
    spans, ids, reference = defaultdict(list), [], []
    for batch in batches:
        assert batch["accepted"] and batch["bytes"] == len(packet(batch["spans"]))
        assert batch["sha256"] == sha256(packet(batch["spans"])).hexdigest()
        for span in batch["spans"]:
            assert all(a["value"] == {"boolValue": False} for a in span.get("attributes", [])
                       if a["key"] == "fault.injected")
            trace = span["traceId"]
            if trace in warm:
                reference.append(span)
            else:
                spans[trace].append(span)
                if span["name"] == "mcp.gateway.receive":
                    ids.append(trace)
    assert len(ids) == len(set(ids)) == len(spans) == 16
    return [spans[t] for t in ids], ids, reference


def relay(source, warm, arm, limits, tmp):
    import resource
    times = {}

    @contextmanager
    def timed(stage):
        begin = process_time_ns()
        yield
        times[stage] = process_time_ns() - begin

    inputs, ids, reference = observations(source, warm)
    profile = "G" if arm.startswith("G") else arm
    audit, spool = tmp / "audit.jsonl", tmp / "spool.bin"
    started = process_time_ns()
    with timed("encode"):
        if arm == "B-critical":
            inputs = [list(filter(critical, group)) for group in inputs]
        elif arm == "C-error-group":
            inputs = [group for group in inputs if any(map(critical, group))]
        encoded = [packet([project(s, profile) for s in group]) for group in inputs if group]
    with timed("audit"):
        groups = defaultdict(list)
        if arm in ("F", "G-audit") and limits["audit"]:
            for raw in (source / "source.jsonl").read_bytes().splitlines(keepends=True):
                groups[json.loads(raw)["trace_id"]].append(raw)
        local = store(audit, (b"".join(groups[t]) for t in ids if groups[t]), limits["audit"])
    with timed("first"):
        rejected = {ids[n - 1] for n in limits.get("refuse", [5])}
        first = send(fits(encoded, first=limits["first"], span=limits["span"]), limits["first"], rejected)
    with timed("spool"):
        disk = store(spool, (len(b).to_bytes(4, "big") + b for _, status, b in first if status == 200), limits["disk"])
        staged = recover(spool)
    with timed("select"):
        policy = arm.removeprefix("G+")
        if policy in ("unisage-edge", "otel-error"):
            chosen = select(staged, policy, reference=[project(s, profile) for s in reference], byte_limit=limits["second"])
            bodies = [b["body"] for b in chosen]
        else:
            bodies = fits((b["body"] for b in staged), first=limits["second"], span=limits["span"])
            bodies = list(bodies)
    with timed("second"):
        second = send(bodies, limits["second"])
    with timed("ipc_parent"):
        begin = monotonic_ns()
        blob = b"\n".join(b for _, status, b in second if status == 200) + b"\n\n" + audit.read_bytes()
        oracle = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "tools.r6_oracle"],
                                                   input=blob, timeout=6))
        elapsed = monotonic_ns() - begin
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    oracle_ns = round((usage.ru_utime + usage.ru_stime) * 1e9)
    times.update(join=oracle["join_cpu_ns"], o7=oracle["o7_cpu_ns"])
    return {"cpu_ns": process_time_ns() - started + oracle_ns, "cpu_components_ns": times,
            "oracle_cpu_ns": oracle_ns, "oracle_peak_rss_kib": oracle["peak_rss_kib"],
            "oracle_roundtrip_ns": elapsed, "oracle_input_bytes": len(blob),
            "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "first": receipts(first),
            "second": receipts(second), "disk": disk, "audit": local, "predictions": oracle["predictions"]}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--worker", nargs=2)
    args = cli.parse_args()
    spec = json.loads(PROTOCOL.read_text())
    manifest = json.loads((args.source / "manifest.json").read_text())
    assert digest(PROTOCOL) == manifest["design_sha256"] and spec["gateway_sha256"] == manifest["gateway_sha256"]
    assert digest(PROTOCOL) == "b57e5a46c60de9ebe75c41ae23c57dfc2cfefc90400ced23465680ab1eaa6605"
    assert digest(ROOT / "tools/o7_spool.py") == "2f38d1800fad7c3ae3c2c73eb34144edfd25e76722bac65a2c099fed9ad3d16d"
    assert digest(ROOT / "tools/fault_diagnosis.py") == "045229554f0057e6da0392fe544da1802e427210888707d94536cfd09d0c3ec0"
    if args.worker:
        budget, arm = args.worker
        limits = {**spec["default_limits"], **spec["limits"][budget]}
        with tempfile.TemporaryDirectory(prefix="r5-worker-") as tmp:
            print(json.dumps(relay(args.source, manifest["warm"], arm, limits, Path(tmp))))
        return
    args.output.mkdir()
    for name, expected in manifest["sha256"].items():
        if name != "truth.json":
            assert digest(args.source / name) == expected
    order = [(b, a) for b in spec["limits"] for a in spec["arms"]]
    Random(spec["seed"]).shuffle(order)
    trials = []
    with (args.output / "journal.jsonl").open("x") as journal:
        for budget, arm in order:
            data = subprocess.check_output([sys.executable, "-B", "-m", "tools.r5_relay", str(args.source),
                                           str(args.output), "--worker", budget, arm], timeout=25)
            record = {"budget": budget, "arm": arm, **json.loads(data)}
            journal.write(json.dumps(record, separators=(",", ":")) + "\n")
            journal.flush()
            trials.append(record)
    assert digest(args.source / "truth.json") == manifest["sha256"]["truth.json"]
    labels = json.loads((args.source / "truth.json").read_text())["labels"]
    summary = [{"budget": row["budget"], "arm": row["arm"], **score(row["predictions"], labels)} for row in trials]
    (args.output / "scores.json").write_text(json.dumps(summary, indent=2) + "\n")
    files = [*args.output.iterdir(), args.source / "manifest.json", PROTOCOL, Path(__file__),
             *(ROOT / "tools" / (name + ".py") for name in ("r5_sampling", "r5_development", "r6_oracle", "o7_spool",
                                                           "fault_diagnosis", "trace_report", "r5_capture"))]
    (args.output / "manifest.json").write_text(json.dumps({p.name: digest(p) for p in files}, indent=2) + "\n")
    print(f"Collected {len(trials)} validation measurements")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    main()
