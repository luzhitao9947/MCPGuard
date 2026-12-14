"""Blind decision-site evaluation with actual pre-dispatch and post-dispatch denials."""
import argparse
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l4_metered import score
from l4_revocation_gaps import Receiver
from m4 import env_for
from s2_principals import write
from servers.documents import DocumentsHandler
from tools.o7_spool import EVENTS, FIELDS
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = {"healthy": 200, "tool_error": 200, "upstream_http": 503, "arguments": 403, "output": 403}


class Peer(DocumentsHandler):
    def dispatch(self, request):
        identity = request["id"]
        self.received.append((identity, self.server.server_port))
        kind = self.labels[identity][1]
        if kind == "upstream_http":
            self.reply(identity, status=503, error={"code": -32001, "message": "Unavailable"})
        else:
            value = "withhold-result" if kind == "output" else "ordinary"
            self.reply(identity, result={"content": [{"type": "text", "text": value}], "isError": kind == "tool_error"})


def measure(binary, root, output, rng):
    routes, policy = root / "registry.json", root / "policy.json"
    write(policy, {"rules": [{"id": "before", "scope": "arguments", "action": "DENY", "pattern": "^withhold-input$"},
                             {"id": "after", "scope": "output", "action": "DENY", "pattern": "^withhold-result$"}]})
    names = ["r" + uuid4().hex[:7] for _ in range(2)]
    labels = [(route, kind) for route in names for kind in EXPECTED] * 2
    rng.shuffle(labels)
    Peer.labels, Peer.received = {uuid4().hex: label for label in labels}, []
    observed = {}
    with ExitStack() as stack:
        ports = {name: stack.enter_context(documents_server(Peer)) for name in names}
        publish(routes, *(entry(name, port) for name, port in ports.items()))
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        server.server_bind()
        server.posts, server.refuse = [], set()
        start_collector(server, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_SECURITY": "pattern", "MCPGUARD_POLICY": str(policy), "MCPGUARD_ROUTE_CONFIG": str(routes),
               "MCPGUARD_OTLP_SPOOL": str(root / "spool.sqlite"), "MCPGUARD_OTLP_PORT": str(server.server_port),
               "MCPGUARD_OTLP_SPOOL_PROFILE": "boundary", "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "1"}
        with gateway_process(str(binary), env=env) as port:
            for trace, (name, kind) in Peer.labels.items():
                query = "withhold-input" if kind == "arguments" else "fixture"
                request = message("tools/call", trace, name=name + "__search", arguments={"query": query})
                status, body = exchange(port, request, {"Authorization": "Bearer " + TOKEN,
                                           "traceparent": f"00-{trace}-1234567890abcdef-01"})
                observed[trace] = status
                assert status == EXPECTED[kind] and body["id"] == trace, (status, kind)
                if status == 200:
                    assert bool(body["result"].get("isError")) == (kind == "tool_error")
            def complete():
                m = metrics(port)
                if len(server.posts) == len(Peer.labels) and not m["mcpguard_telemetry_spool_pending"] and (
                        m["mcpguard_telemetry_export_spans_delivered_total"] == sum(len(b["spans"]) for b in server.posts)):
                    return m
            final = wait(complete)
    assert Counter(Peer.received) == Counter((t, ports[name]) for t, (name, kind) in Peer.labels.items() if kind != "arguments")
    assert {b["trace"] for b in server.posts} == Peer.labels.keys() and all(b["status"] == 200 for b in server.posts)
    write(output / "observed.json", {"ports": ports, "http": observed, "dispatch": Peer.received, "metrics": final})
    write(output / "receipts.json", server.posts)
    write(output / "labels.json", Peer.labels)


def diagnose(directory, root, rng):
    posts = json.loads((directory / "receipts.json").read_bytes())
    batches = []
    for post in posts:
        filtered = []
        for s in post["spans"]:
            if s["name"] not in EVENTS:
                continue
            span = {k: s[k] for k in ("name", "status", "traceId", "spanId", "parentSpanId") if k in s}
            span["attributes"] = [x for x in s.get("attributes", []) if x["key"] in FIELDS - {"mcp.security.reason"}]
            filtered.append(span)
        batches.append({"accepted": True, "spans": filtered})
    rng.shuffle(batches)
    data = json.dumps(batches)
    assert not any(t in data for t in ("withhold", "mcp.security.reason", TOKEN))
    classifier = root / "classifier"
    (classifier / "tools").mkdir(parents=True)
    for name in ("l4_decision_sites", "o7_spool", "fault_diagnosis", "trace_report"):
        shutil.copyfile(ROOT / "tools" / (name + ".py"), classifier / "tools" / (name + ".py"))
    result = subprocess.check_output([sys.executable, "-B", "-m", "tools.l4_decision_sites"], input=data,
                                     cwd=classifier, env={}, text=True, timeout=10)
    write(directory / "blind.json", batches)
    predictions = json.loads(result)
    write(directory / "predictions.json", predictions)
    labels = json.loads((directory / "labels.json").read_bytes())
    truth = {t: [] if kind == "healthy" else [("gateway", "policy_denied")] if kind in {"arguments", "output"}
             else [(name, kind)] for t, (name, kind) in labels.items()}
    scores = {}
    for key, guesses in predictions.items():
        assert len(guesses) == len(labels) and {g["trace_id"] for g in guesses} == labels.keys()
        scores[key] = score(guesses, truth)
        exact = {}
        for kind in EXPECTED:
            subset = {t for t, (_, k) in labels.items() if k == kind}
            exact[kind] = sum((g["status"] == "HEALTHY" if kind == "healthy" else
                {(c["server"], c["boundary"]) for c in g["candidates"] if c["evidence"] == "observed"} ==
                set(truth[g["trace_id"]])) for g in guesses if g["trace_id"] in subset)
        assert sum(exact.values()) == scores[key]["exact"]
        scores[key]["exact_by_kind"] = exact
    new, old = scores["decision_sites"], scores["o7"]
    scores["criterion_met"] = new["false_alarms"] <= old["false_alarms"] and all(
        new["exact_by_kind"][k] - old["exact_by_kind"][k] >= int(k in {"output", "arguments"}) for k in EXPECTED)
    return scores


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--protocol", type=Path, required=True)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    args.output.mkdir()
    shutil.copyfile(args.protocol, args.output / "protocol.md")
    rng = Random(8845271)
    with tempfile.TemporaryDirectory(prefix="site-") as tmp:
        measure(binary, Path(tmp), args.output, rng)
        stats = diagnose(args.output, Path(tmp), rng)
    write(args.output / "report.json", stats)
    write(args.output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "classifier_sha256": digest(ROOT / "tools/l4_decision_sites.py"), "o7_sha256": digest(ROOT / "tools/o7_spool.py"),
        "sha256": {p.name: digest(p) for p in args.output.iterdir()}})
    print(stats)
