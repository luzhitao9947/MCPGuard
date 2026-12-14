"""Use an actual, capped second OTLP hop and score server/boundary sets after diagnosis."""
import argparse
from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import socket
from socketserver import UDPServer
from statistics import quantiles
import tempfile
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from h5_https import certificate, tls_fixture
from l4_retention_comparison import ARMS, BODY_BUDGET, Peer, projected
from m4 import env_for
from p5_trusted_dns import DNS, serving
from s2_principals import write
from tools.o7_spool import FIELDS, candidates, collector_rows
from tools.trace_report import read_rows
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector

PROFILES = {**ARMS, "E+": "diagnostic-upload"}
LABELS = ("healthy", "slow", "tool_error", "response_missing", "upstream_http", "connect_failure",
          "tls_verification_failed", "dns_no_current_address", "authentication_denied", "compound")
STATUS = dict(zip(LABELS, (200, 200, 200, 502, 503, 502, 502, 502, 401, 200), strict=True))


class LocalPeer(Peer):
    def dispatch(self, incoming):
        if incoming["method"] == "tools/list":
            self.reply(incoming["id"], status=503, error={"code": -32001, "message": "fixture busy"})
            return
        if self.cases[incoming["id"]] == "slow":
            sleep(.025)
        super().dispatch(incoming)


class Hop(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        server = self.server
        length = int(self.headers["Content-Length"])
        assert self.path == "/v1/traces" and 0 < length <= 1048576
        body = self.rfile.read(length)
        assert len(body) == length and len(server.batches) < 128
        spans = json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        server.batches.append({"accepted": True, "spans": spans, "bytes": length, "sha256": sha256(body).hexdigest()})
        server.size += length
        if server.target and server.size <= BODY_BUDGET:
            with closing(HTTPConnection("127.0.0.1", server.target, timeout=1)) as connection:
                connection.request("POST", self.path, body, {"Content-Type": "application/json"})
                response = connection.getresponse()
                assert response.status == 200 and response.read() == b"{}"
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def hop(stack, target=None):
    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Hop, bind_and_activate=False))
    server.server_bind()
    server.batches, server.size, server.target = [], 0, target
    start_collector(server, stack)
    return server


def score(predictions, truth):
    index = {p["trace_id"]: p for p in predictions}
    assert len(index) == len(predictions) and index.keys() <= truth.keys()
    tp = fp = fn = exact = covered = alarms = normal = 0
    for trace, target in truth.items():
        result = index.get(trace, {"status": "ABSTAIN", "candidates": []})
        found = {(c["server"], c["boundary"]) for c in result["candidates"] if c["evidence"] == "observed"}
        expected = {tuple(pair) for pair in target}
        tp += len(found & expected)
        fp += len(found - expected)
        fn += len(expected - found)
        covered += result["status"] != "ABSTAIN"
        exact += found == expected if expected else result["status"] == "HEALTHY"
        normal += not expected
        alarms += bool(found) and not expected
    return {"tp": tp, "fp": fp, "fn": fn, "exact": exact, "requests": len(truth),
            "precision": tp / (tp + fp) if tp + fp else None, "recall": tp / (tp + fn),
            "f1": 2 * tp / (2 * tp + fp + fn), "coverage": covered / len(truth),
            "abstention_rate": 1 - covered / len(truth), "selective_accuracy": exact / covered if covered else None,
            "false_alarms": alarms, "normal": normal, "false_alarm_rate": alarms / normal}


def evaluate(directory, ingress, egress, audit, truth):
    assert egress.size <= BODY_BUDGET < ingress.size
    count = len(egress.batches)
    assert egress.batches == ingress.batches[:count]
    assert egress.size + ingress.batches[count]["bytes"] > BODY_BUDGET
    write(directory / "ingress.json", ingress.batches)
    write(directory / "egress.json", egress.batches)
    sizes = [batch["bytes"] for batch in ingress.batches]
    observations = {}
    for key in ("network", "all", "spans", "serialized"):
        if key == "network":
            charged, batches = egress.size, egress.batches
        else:
            charged, spans = projected(ingress.batches, sizes, truth.keys(), key)
            batches = [{"accepted": True, "spans": spans}]
        start = monotonic_ns()
        rows = list(collector_rows(batches))
        if audit:
            for row in read_rows([audit]):
                row["attributes"] = {k: v for k, v in row["attributes"].items() if k in FIELDS}
                rows.append(row)
        guesses = candidates(rows)
        elapsed = monotonic_ns() - start
        write(directory / (key + "-predictions.json"), guesses)
        stats = score(guesses, truth)
        observations[key] = {**stats, "diagnosis_ns": elapsed, "spans": sum(len(b["spans"]) for b in batches),
            "bytes": charged if key != "spans" else None,
            "bytes_per_correct": charged / stats["exact"] if stats["exact"] and key != "spans" else None}
    return observations


def measure(binary, directory, root, arm, env, names, resolver, cases, truth):
    directory.mkdir()
    calls = []
    audit = root / "audit.jsonl" if arm == "F" else None
    with ExitStack() as stack:
        remote = hop(stack)
        local = hop(stack, remote.server_port)
        env = {**env, "MCPGUARD_OTLP_PORT": str(local.server_port)}
        if arm in {"A", "B", "C"}:
            env["MCPGUARD_OTLP_RETENTION"] = PROFILES[arm]
        else:
            env.update(MCPGUARD_OTLP_SPOOL_PROFILE=PROFILES[arm], MCPGUARD_OTLP_SPOOL=str(root / (arm + ".sqlite")),
                       MCPGUARD_OTLP_SPOOL_ROWS="32", MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB="64",
                       MCPGUARD_OTLP_SPOOL_DATABASE_KIB="256", MCPGUARD_OTLP_SPOOL_WIRE_GROUPS="1")
        if audit:
            env["MCPGUARD_TRACE_LOG"] = str(audit)
        before = len(resolver.queries)
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            wait(lambda: len(resolver.queries) > before)
            initial = resource_sample(pid)
            for trace, label in cases.items():
                bearer = "local-denied-fixture" if label == "authentication_denied" else TOKEN
                auth = {"Authorization": "Bearer " + bearer, "traceparent": f"00-{trace}-1234567890abcdef-01"}
                request = message("tools/list", trace) if label == "compound" else message("tools/call", trace,
                          name=names.get(label, names["upstream_http"]) + "__search", arguments={"query": "metered-private"})
                start = monotonic_ns()
                code, body = exchange(port, request, auth)
                elapsed = monotonic_ns() - start
                assert code == STATUS[label], (code, label)
                if code == 200:
                    assert body["id"] == trace
                    if label == "compound":
                        assert [t["name"] for t in body["result"]["tools"]] == [names["healthy"] + "__search"]
                    else:
                        assert bool(body["result"].get("isError")) == (label == "tool_error")
                calls.append({"trace": trace, "http": code, "client_ns": elapsed})
            expected = {trace: {"compound": 8, "authentication_denied": 2}.get(label, 4)
                        for trace, label in cases.items()}

            def done():
                snapshot = metrics(port)
                if snapshot["mcpguard_telemetry_export_spans_delivered_total"] != sum(expected.values()):
                    return None
                return snapshot if not any(snapshot[key] for key in (
                    "mcpguard_telemetry_queue_depth", "mcpguard_telemetry_spool_pending",
                    "mcpguard_telemetry_critical_pending")) else None
            final = wait(done)
            last = resource_sample(pid)
    spans = [span for batch in local.batches for span in batch["spans"]]
    assert Counter(span["traceId"] for span in spans) == expected
    assert len(spans) == len({(s["traceId"], s["spanId"]) for s in spans}) == final["mcpguard_telemetry_export_spans_delivered_total"]
    assert not any(secret in json.dumps(spans) for secret in (TOKEN, "metered-private", "local-denied-fixture"))
    if arm in ("E", "E+"):
        for row in collector_rows(local.batches):
            upload = row["attributes"].get("mcp.transport.uploaded_bytes")
            if upload is not None:
                assert arm == "E+" and row["event"] == "mcp.upstream.request" and row["failed"]
            if arm == "E+" and row["event"] == "mcp.upstream.request" and cases[row["trace_id"]] == "response_missing":
                assert upload and upload > 0
    if audit:
        (directory / "audit.jsonl").write_bytes(audit.read_bytes())
    write(directory / "metrics.json", final)
    write(directory / "client.json", calls)
    results = evaluate(directory, local, remote, audit, truth)
    report = {"profile": PROFILES[arm], "first_hop_bytes": local.size, "second_hop_bytes": remote.size,
              "audit_bytes": audit.stat().st_size if audit else 0, "cpu_ticks": last["cpu_ticks"] - initial["cpu_ticks"],
              "peak_rss_kib": last["peak_rss_kib"], "disk_peak": final["mcpguard_telemetry_spool_disk_peak_bytes"],
              "database_peak": final["mcpguard_telemetry_spool_database_peak_bytes"],
              "request_p99_ms": quantiles([c["client_ns"] / 1e6 for c in calls], n=100, method="inclusive")[98], **results}
    write(directory / "report.json", report)
    return report


def window(binary, directory, root, seed, ports, ca, resolver, trial):
    directory.mkdir()
    root.mkdir()
    rng = Random(seed)
    labels = list(LABELS) * 2
    rng.shuffle(labels)
    order = ["E+", "G", "D", "A", "F"] if trial else list(PROFILES)
    rng.shuffle(order)
    aliases = list("abcde")
    rng.shuffle(aliases)
    kinds = ("healthy", "upstream_http", "connect_failure", "tls_verification_failed", "dns_no_current_address")
    names = dict(zip(kinds, aliases, strict=True))
    routes = directory / "routes.json"
    publish(routes, entry(aliases[0], ports[0], https=True, address="127.0.0.1", tls_name="peer.test.invalid"),
            entry(aliases[1], ports[1]), entry(aliases[2], ports[2]),
            entry(aliases[3], ports[3], https=True, address="127.0.0.1", tls_name="different.test.invalid"),
            entry(aliases[4], ports[4], https=True, tls_name="peer.example.invalid", dns_cidr="127.0.0.0/24"))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_METRICS": "on",
           "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_UPSTREAM_CA": str(ca),
           "MCPGUARD_UPSTREAM_DNS_SERVER": f"127.0.0.1:{resolver.server_address[1]}"}
    cases = LocalPeer.cases = {uuid4().hex: label for label in labels}
    write(directory / "plan.json", {"seed": seed, "order": order, "ids": list(cases)})
    truth = {}
    for trace, label in cases.items():
        if label == "compound":
            truth[trace] = [(names[k], k) for k in kinds[1:]]
        elif label == "authentication_denied":
            truth[trace] = [("gateway", label)]
        elif label in {"healthy", "slow"}:
            truth[trace] = []
        else:
            truth[trace] = [(names.get(label, aliases[1]), label)]
    reports = {arm: measure(binary, directory / arm, root, arm, env, names, resolver, cases, truth) for arm in order}
    write(directory / "truth.json", {"cases": cases, "expected": truth})
    g, control = (reports[k]["network"] for k in ("G", "E+"))
    gain = g["exact"] - control["exact"]
    summary = {"seed": seed, "exact": {arm: entry["network"]["exact"] for arm, entry in reports.items()},
               "gain": gain, "met": gain >= 1 and g["false_alarms"] <= control["false_alarms"]}
    print(json.dumps(summary), flush=True)
    return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--protocol", type=Path, required=True)
    cli.add_argument("--trial", action="store_true")
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    output = args.output
    protocol = args.protocol.read_bytes()
    if not args.trial and digest(binary).encode() not in protocol:
        raise ValueError("Executable is outside the declared protocol")
    output.mkdir()
    (output / "protocol.md").write_bytes(protocol)
    with tempfile.TemporaryDirectory(prefix="l4-capped-") as scratch, ExitStack() as stack:
        root = Path(scratch)
        ca = certificate(root, "authority")
        leaf = certificate(root, "server", "DNS:peer.test.invalid", ca)
        busy = stack.enter_context(documents_server(LocalPeer))
        closed = stack.enter_context(socket.socket())
        closed.bind(("127.0.0.1", 0))
        resolver = stack.enter_context(UDPServer(("127.0.0.1", 0), DNS))
        resolver.answers, resolver.queries = (), []
        stack.enter_context(serving(resolver))
        tls = [stack.enter_context(tls_fixture(leaf)) for _ in range(3)]
        ports = (tls[0], busy, closed.getsockname()[1], tls[1], tls[2])
        seeds = [40771] if args.trial else [298147, 509923, 674153]
        findings = [window(binary, output / str(seed), root / str(seed), seed, ports, ca[0], resolver, args.trial)
                    for seed in seeds]
        write(output / "resolver.json", resolver.queries)
    write(output / "comparison.json", {"trial": args.trial, "windows": findings,
          "criterion_met": None if args.trial else all(w["met"] for w in findings)})
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "o7_sha256": digest(Path(__file__).parents[2] / "tools/o7_spool.py"),
          "budget_source_sha256": digest(Path(__file__).with_name("l4_retention_comparison.py")),
          "sha256": {str(p.relative_to(output)): digest(p) for p in output.rglob("*") if p.is_file()}})

