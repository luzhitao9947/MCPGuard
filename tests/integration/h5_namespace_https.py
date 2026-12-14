"""Use a static TLS pin across a private veth and measure a concurrent link/peer failure."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from m1 import documents_server, gateway_process
from m4 import env_for
from h5_https import certificate, tls_fixture
from u3_registry import entry, publish
from agents.deterministic import exchange, message
from network_lab.run import command, namespace, ns, qdisc, start
from servers.operations import OperationsHandler
from tools.diagnosis_eval import evaluate_joint
from tools.trace_report import lifecycle_projection, read_rows
from tools.v2_archive import sha


ROOT = Path(__file__).resolve().parents[2]


class Busy(OperationsHandler):
    def fixture_reply(self, request_id, method, params):
        self.reply(request_id, status=503, error={"code": -32000, "message": "Synthetic arithmetic service unavailable"})


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def ipv6_crossover(binary, output, parent_namespace):
    if os.readlink("/proc/self/ns/net") == parent_namespace:
        raise RuntimeError("Private network namespace required")
    address, name = "fd21:203:2::2", "isolated.invalid"
    ca = certificate(output, "lab-root")
    leaf = certificate(output, "lab-server", f"DNS:{name}", ca)
    trace = output / "transport.jsonl"
    with ExitStack() as stack:
        command("ip", "link", "set", "lo", "up")
        peer = namespace(stack, "mg-up", "mg-srv", "10.203.2")
        command("ip", "-6", "addr", "add", "fd21:203:2::1/64", "dev", "mg-up", "nodad")
        command(*ns(peer, "ip", "-6", "addr", "add", f"{address}/64", "dev", "mg-srv", "nodad"))
        _, listening = start(stack, ns(peer, sys.executable, "-B", __file__, "--serve", str(leaf[0]), str(leaf[1]),
                                      "--peer-address", address))
        statuses = {}
        for label, tls_name in (("pinned", name), ("different-san", "wrong.invalid")):
            routes = output / f"route-{label}.json"
            publish(routes, entry("documents", int(listening), "search", https=True, address=address, tls_name=tls_name))
            env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_UPSTREAM_CA": str(ca[0]),
                   "MCPGUARD_TRACE_LOG": str(trace)}
            with gateway_process(str(binary), env=env) as gateway:
                status, body = exchange(gateway, message("tools/call", label, name="documents__search", arguments={"query": "闸门"}))
                if label == "pinned":
                    assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
                else:
                    assert status == 502 and "error" in body
                statuses[label] = status
    assert any(row["attributes"].get("mcp.transport.result") == "tls_verification_failed" for row in read_rows([trace]))
    report = {"address_family": "IPv6", "network": "private veth", "pinned_address": address, "http_status": statuses,
              "certificate_verification_failure_observed": True}
    save(output / "report.json", report)
    files = ("route-pinned.json", "route-different-san.json", "transport.jsonl", "report.json")
    save(output / "manifest.json", {"gateway_sha256": sha(binary), "runner_sha256": sha(Path(__file__)),
         "sha256": {name: sha(output / name) for name in files}})
    print(json.dumps(report))


def crossover(binary, output, parent_namespace):
    if os.readlink("/proc/self/ns/net") == parent_namespace:
        raise RuntimeError("Private network namespace required")
    ca = certificate(output, "lab-root")
    leaf = certificate(output, "lab-server", "DNS:isolated.invalid", ca)
    routes, trace = output / "routes.json", output / "transport.jsonl"
    with ExitStack() as stack:
        command("ip", "link", "set", "lo", "up")
        peer = namespace(stack, "mg-up", "mg-srv", "10.203.2")
        _, listening = start(stack, ns(peer, sys.executable, "-B", __file__, "--serve", str(leaf[0]), str(leaf[1])))
        ops = stack.enter_context(documents_server(Busy))
        publish(routes, entry("documents", int(listening), "search", https=True, address="10.203.2.2", tls_name="isolated.invalid"),
                entry("operations", ops, "add"))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_UPSTREAM_CA": str(ca[0]),
               "MCPGUARD_TRACE_LOG": str(trace)}
        gateway = stack.enter_context(gateway_process(str(binary), env=env))

        def healthy(identity):
            status, body = exchange(gateway, message("tools/call", identity, name="documents__search", arguments={"query": "闸门"}))
            assert status == 200 and body["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
            return status

        baseline = healthy("before")
        command("tc", "qdisc", "add", "dev", "mg-up", "root", "netem", "loss", "100%")
        try:
            before = qdisc()
            case = uuid4().hex
            status, response = exchange(gateway, message("tools/list", case),
                                        {"traceparent": f"00-{case}-1234567890abcdef-01"})
            after = qdisc()
        finally:
            command("tc", "qdisc", "del", "dev", "mg-up", "root")
        assert status == 504 and "error" in response
        dropped = sum(row.get("drops", 0) for row in after) - sum(row.get("drops", 0) for row in before)
        assert dropped
        restored = healthy("after")

    observed = lifecycle_projection(read_rows([trace]), [{"case": case, "http": {"status": status}}])
    save(output / "observed.json", observed)
    truth = [{"case": case, "labels": [["documents", "transfer_timeout"], ["operations", "upstream_http"]]}]
    predictions = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
        str(output / "observed.json"), "--level", "O5"], cwd=ROOT, text=True, timeout=10))
    report = {"baseline_status": baseline, "fault_status": status, "restored_status": restored, "link_drops": dropped,
              "qdisc_before": before, "qdisc_after": after, "visible_failures": evaluate_joint(predictions, truth)}
    assert report["visible_failures"]["exact_match"] == 1
    save(output / "truth.json", truth)
    save(output / "predictions.json", predictions)
    save(output / "report.json", report)
    files = ("routes.json", "transport.jsonl", "observed.json", "truth.json", "predictions.json", "report.json")
    save(output / "manifest.json", {"gateway_sha256": sha(binary), "runner_sha256": sha(Path(__file__)),
         "sha256": {name: sha(output / name) for name in files}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--inside")
    cli.add_argument("--ipv6", action="store_true")
    cli.add_argument("--peer-address", default="10.203.2.2")
    cli.add_argument("--serve", type=Path, nargs=2)
    args = cli.parse_args()
    if args.serve:
        with tls_fixture(args.serve, args.peer_address) as port:
            print(port, flush=True)
            while True:
                import time
                time.sleep(30)
    elif args.inside:
        (ipv6_crossover if args.ipv6 else crossover)(args.gateway, args.output, args.inside)
    else:
        output = args.output.resolve()
        output.mkdir()
        parent = os.readlink("/proc/self/ns/net")
        box = ["unshare", "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child", "--mount-proc"]
        payload = [sys.executable, "-B", __file__, "--inside", parent, "--gateway", str(args.gateway.resolve(strict=True)),
                   "--output", str(output)]
        if args.ipv6:
            payload.append("--ipv6")
        subprocess.run(box + payload, cwd=ROOT, check=True, timeout=45)
