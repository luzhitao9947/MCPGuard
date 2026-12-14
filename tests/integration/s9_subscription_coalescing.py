"""Observe coalescing, a new listener and immediate revocation on real MCP streams."""
import argparse
import json
from pathlib import Path
import signal
import tempfile
from time import monotonic_ns

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from p7_subscriptions import acknowledged, auth, changed, listen, parse_event
from s2_principals import write
from tools.v2_stream_experiment import digest, tree_hash
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry
from u3_revocation import revoke
from u3_snapshot import write_version


def verify(binary, output, root, upstream):
    initial, policy, revoked = (output / name for name in ("start.json", "policy.json", "revoke.json"))
    candidate = root / "next.json"
    write_version(initial, "base", entry("docs", upstream))
    write(policy, {"rules": []})
    write(revoked, ["docs__search"])
    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_SECURITY": "full", "MCPGUARD_METRICS": "on",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(root / "pins.sqlite"),
           "MCPGUARD_ROUTE_CONFIG": str(initial), "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_ROUTE_STATE": str(root / "routes.sqlite"), "MCPGUARD_REVOKE": str(revoked),
           "MCPGUARD_SUBSCRIPTIONS": "on", "MCPGUARD_SUBSCRIPTION_SECONDS": "4",
           "MCPGUARD_SUBSCRIPTION_COALESCE_MS": "1000"}
    published = {}

    def publish(port, pid, version):
        write_version(candidate, version, entry("docs", upstream))
        published[version] = candidate.read_bytes()
        change(port, pid, signal.SIGHUP, "published")

    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
        with listen(port, "before-publications") as old:
            acknowledged(old, "before-publications")
            begin = monotonic_ns()
            publish(port, pid, "first")
            publish(port, pid, "second")
            publication_ns = monotonic_ns() - begin
            assert publication_ns < 1_000_000_000, publication_ns
            with listen(port, "after-publications") as new:
                acknowledged(new, "after-publications")
                changed(old, "before-publications")
                assert parse_event(old)["id"] == "before-publications"
                assert parse_event(old) is None
                assert parse_event(new)["id"] == "after-publications"
                assert parse_event(new) is None

        with listen(port, "revoke-priority") as stream:
            acknowledged(stream, "revoke-priority")
            publish(port, pid, "third")
            start = monotonic_ns()
            revoke(port, pid, "published")
            changed(stream, "revoke-priority")
            assert parse_event(stream)["id"] == "revoke-priority"
            assert parse_event(stream) is None
            revoke_ns = monotonic_ns() - start
            assert revoke_ns < 1_000_000_000, revoke_ns
            status, _ = exchange(port, message("tools/call", "revoked", name="docs__search", arguments={"query": "fixture"}), auth())
            assert status == 403

    report = {"gateway_sha256": digest(binary), "publications": 2, "notifications_for_existing_stream": 1,
              "notifications_replayed_to_new_stream": 0, "observed_publication_window_ns": publication_ns,
              "observed_revocation_to_stream_terminal_ns": revoke_ns, "revocation_stream_terminated": True}
    for version, document in published.items():
        (output / (version + ".json")).write_bytes(document)
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="s9-subscriptions-") as temp, documents_server() as upstream:
        root = Path(temp)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root, upstream)
