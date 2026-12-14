"""Test O7 on independent real TLS and DNS observations, including healthy TLS."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
from socketserver import UDPServer
import tempfile
from uuid import uuid4

from m1 import gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import Receiver, wait
from h5_https import certificate, tls_fixture
from m4 import env_for
from p5_trusted_dns import DNS, serving
from s2_principals import write
from tools.o7_spool import candidates, collector_rows
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics, start_collector


def run(binary, root, output, profile, ca, ports, resolver):
    output.mkdir()
    routes, audit = output / "routes.json", output / "audit.jsonl"
    up = [entry("verified", ports[0], https=True, address="127.0.0.1", tls_name="trusted-lab.invalid"),
          entry("badname", ports[1], https=True, address="127.0.0.1", tls_name="other-lab.invalid"),
          entry("unresolved", ports[2], https=True, tls_name="peer.example.invalid", dns_cidr="127.0.0.0/24")]
    publish(routes, *up)
    truth = {}
    with ExitStack() as stack:
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.available, collector.batches = True, []
        start_collector(collector, stack)
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_METRICS": "on", "MCPGUARD_UPSTREAM_CA": str(ca), "MCPGUARD_TRACE_LOG": str(audit),
               "MCPGUARD_UPSTREAM_DNS_SERVER": f"127.0.0.1:{resolver.server_address[1]}",
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL_PROFILE": profile,
               "MCPGUARD_OTLP_SPOOL": str(root / (profile + ".sqlite")), "MCPGUARD_OTLP_SPOOL_ROWS": "16",
               "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256", "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64"}
        previous_queries = len(resolver.queries)
        with gateway_process(str(binary), env=env) as port:
            wait(lambda: len(resolver.queries) > previous_queries)
            for route, label, expected in (("verified", "healthy", 200), ("badname", "tls_verification_failed", 502),
                                           ("unresolved", "dns_no_current_address", 502)):
                trace = uuid4().hex
                request = message("tools/call", "holdout-" + route, name=route + "__search", arguments={"query": "fixture"})
                status, _ = exchange(port, request, {"Authorization": "Bearer " + TOKEN,
                    "traceparent": f"00-{trace}-1234567890abcdef-01"})
                assert status == expected
                truth[trace] = label
            prefix = "mcpguard_telemetry_spool_"
            wait(lambda: (m := metrics(port))[prefix + 'groups_total{outcome="buffered"}'] == 3 and not m[prefix + "pending"])
    records = list(collector_rows(collector.batches))
    write(output / "collector.json", collector.batches)
    write(output / "truth.json", truth)

    def assess(rows, filename):
        diagnosed = candidates(rows)
        assert len(diagnosed) == 3
        valid = 0
        for result in diagnosed:
            expected = truth[result["trace_id"]]
            observed = {row["boundary"] for row in result["candidates"] if row["evidence"] == "observed"}
            valid += observed == {expected} if expected != "healthy" else result["status"] == "HEALTHY"
        write(output / filename, diagnosed)
        return valid

    native = assess(records, "o7.json")
    combined = assess([*records, *read_rows([audit])], "o7-with-audit.json")
    assert native == (3 if profile == "diagnostic" else 1) and combined == 3
    return {"cases": 3, "collector_only_exact": native, "collector_audit_exact": combined, "collector_spans": len(records)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    output = args.output.resolve()
    output.mkdir()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="s8-holdout-") as native, ExitStack() as stack:
        root = Path(native)
        ca = certificate(root, "holdout-ca")
        leaf = certificate(root, "holdout", "DNS:trusted-lab.invalid", ca)
        shutil.copyfile(ca[0], output / "fixture-ca.pem")
        shutil.copyfile(leaf[0], output / "fixture-leaf.pem")
        peers = tuple(stack.enter_context(tls_fixture(leaf)) for _ in range(3))
        resolver = stack.enter_context(UDPServer(("127.0.0.1", 0), DNS))
        resolver.answers, resolver.queries = (), []
        stack.enter_context(serving(resolver))
        report = {profile: run(binary, root, output / profile, profile, ca[0], peers, resolver)
                  for profile in ("structure", "diagnostic")}
        write(output / "dns-queries.json", resolver.queries)
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {str(item.relative_to(output)): digest(item)
        for item in output.rglob("*") if item.is_file()}})
    print(json.dumps(report))
