"""Exercise a tenant budget shared by queued and active requests under separate credentials."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from s4_disjoint_queue import Slow
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u9_telemetry_backoff import metrics


class Peer(DocumentsHandler):
    work = []

    def dispatch(self, request):
        if request["method"] == "tools/call":
            self.work.append(request["id"])
        super().dispatch(request)


def verify(binary, output):
    routes, policy, allowed = (output / name for name in ("routes.json", "policy.json", "principals.json"))
    write(policy, {"rules": []})
    write(allowed, {"authorization_generation": "shared-budget", "tenant_limits": {"shared": 2}, "principals": [
        principal("caller-a", "shared", ALPHA, ["left__search"], False),
        principal("caller-b", "shared", BETA, ["left__search", "right__search"], False),
        principal("caller-c", "independent", ROTATED, ["right__search"], False),
    ]})
    with (tempfile.TemporaryDirectory(prefix="mcpguard-s4-tenant-") as native, documents_server(Slow) as left,
          documents_server(Peer) as right):
        baseline = Path(native) / "pins.sqlite"
        publish(routes, entry("left", left, max_active=1), entry("right", right, max_active=2))
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_PRINCIPALS_FILE": str(allowed),
               "MCPGUARD_BASELINES": str(baseline), "MCPGUARD_POLICY": str(policy), "MCPGUARD_METRICS": "on",
               "MCPGUARD_MAX_ACTIVE": "4", "MCPGUARD_MAX_QUEUE": "4", "MCPGUARD_QUEUE_MS": "3000",
               "MCPGUARD_QUEUE_POLICY": "disjoint"}
        with gateway_process(str(binary), env=env) as gateway:
            def rpc(token, method, identity, **params):
                return exchange(gateway, message(method, identity, **params), {"Authorization": "Bearer " + token})

            def call(token, identity, name):
                return rpc(token, "tools/call", identity, name=name, arguments={"query": "闸门"})

            assert rpc(BETA, "tools/list", "enroll")[0] == 200
            for name in ("left__search", "right__search"):
                approval(str(binary), baseline, name, pins(baseline, "@registry/" + name, 0)[1])
            with ThreadPoolExecutor(2) as pool:
                active = pool.submit(call, ALPHA, "holder", "left__search")
                try:
                    assert Slow.entered.wait(2)
                    queued = pool.submit(call, BETA, "queued", "left__search")
                    wait(lambda: metrics(gateway)["mcpguard_proxy_queued_requests"] == 1)
                    assert call(BETA, "tenant-denied", "right__search")[0] == 503
                    assert Peer.work == [] and not queued.done()
                    assert call(ROTATED, "independent", "right__search")[0] == 200
                    assert Peer.work == ["independent"] and not active.done()
                finally:
                    Slow.release.set()
                assert active.result(timeout=3)[0] == 200 and queued.result(timeout=3)[0] == 200
            assert call(BETA, "released", "right__search")[0] == 200
            assert Peer.work == ["independent", "released"]
            key = 'mcpguard_response_reason_total{reason="gateway_tenant_limit"}'
            assert metrics(gateway)[key] == 1
    report = {"gateway_sha256": digest(binary), "tenant_limit": 2, "held_active": 1, "held_queued": 1,
              "tenant_denials": 1, "denied_business_dispatches": 0,
              "independent_completed_during_saturation": True, "tenant_admitted_after_release": True}
    write(output / "report.json", report)
    write(output / "manifest.json", {"source_tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
        "gateway_sha256": digest(binary), "sha256": {path.name: digest(path) for path in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s4-tenant-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output)
