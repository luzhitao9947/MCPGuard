"""Verify atomic authorization publication across live gateway work."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import IncompleteRead
import json
from pathlib import Path
import signal
import tempfile
from threading import Event

from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from p3_mrtr_registry import Left, Right
from p7_subscriptions import acknowledged, listen, parse_event
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics


class Held(Left):
    business = []
    entered, resume = Event(), Event()

    def dispatch(self, request):
        if request["method"] != "tools/call":
            super().dispatch(request)
            return
        self.business.append(request["id"])
        self.entered.set()
        assert self.resume.wait(8)
        try:
            self.reply(request["id"], result={"content": []})
        except (BrokenPipeError, ConnectionResetError):
            pass


def verify(binary, output):
    trace, routes, candidate, policy, mrtr = (output / name for name in
        ("gateway.jsonl", "routes.json", "candidate.json", "policy.json", "mrtr.json"))
    original = {"authorization_generation": "initial-auth", "principals": [
        principal("alpha", "tenant-a", ALPHA, ["left__search", "right__search"], True),
        principal("beta", "tenant-b", BETA, ["right__search"], True),
    ]}
    next_auth = deepcopy(original)
    next_auth["authorization_generation"] = "rotated-auth"
    next_auth["principals"][0] = {**principal("alpha", "tenant-a", ROTATED, ["right__search"], False),
                                   "credential_generation": 3}
    write(policy, {"rules": []})
    write(mrtr, {"tools": [{"tool": "right__search", "pending": 3, "per_client": 1}]})
    with (tempfile.TemporaryDirectory(prefix="mcpguard-auth-publish-") as tmp, documents_server(Held) as left,
          documents_server(Right) as right):
        state, baseline = Path(tmp) / "routes.sqlite", Path(tmp) / "pins.sqlite"
        initial = {"schema_version": 2, "config_version": "startup", "authorization": original,
                   "upstreams": [entry("left", left, max_active=1), entry("right", right)]}
        write(routes, initial)
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_ROUTE_RELOAD": str(candidate),
               "MCPGUARD_ROUTE_STATE": str(state), "MCPGUARD_BASELINES": str(baseline),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_TRACE_LOG": str(trace),
               "MCPGUARD_METRICS": "on", "MCPGUARD_MAX_QUEUE": "8", "MCPGUARD_QUEUE_MS": "4000",
               "MCPGUARD_MRTR_CONFIG": str(mrtr), "MCPGUARD_SUBSCRIPTIONS": "on"}

        def rpc(port, token, method, identity, **params):
            return exchange(port, message(method, identity, **params), {"Authorization": "Bearer " + token})

        def call(port, token, identity, tool, **params):
            return rpc(port, token, "tools/call", identity, name=tool, arguments={"query": "same"}, **params)

        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            assert rpc(port, ALPHA, "tools/list", "enroll")[0] == 200
            for name in ("left__search", "right__search"):
                approval(str(binary), baseline, name, pins(baseline, "@registry/" + name, 0)[1])
            status, old_ticket = call(port, ALPHA, "old-ticket", "right__search")
            assert status == 200 and old_ticket["result"]["requestState"]
            token = old_ticket["result"]["requestState"]
            invalid = {**next_auth, "authorization_generation": original["authorization_generation"]}
            write(candidate, {**initial, "config_version": "wrong-generation", "authorization": invalid})
            change(port, pid, signal.SIGHUP, "rejected")
            reused_epoch = deepcopy(next_auth)
            reused_epoch["principals"][0]["credential_generation"] = 2
            write(candidate, {**initial, "config_version": "wrong-credential-epoch", "authorization": reused_epoch})
            change(port, pid, signal.SIGHUP, "rejected")
            assert rpc(port, ALPHA, "server/discover", "unchanged")[0] == 200
            assert rpc(port, ROTATED, "server/discover", "not-yet-published")[0] == 401
            with listen(port, "old-subscription", ALPHA) as stream, ThreadPoolExecutor(2) as pool:
                acknowledged(stream, "old-subscription")
                current = pool.submit(call, port, ALPHA, "running", "left__search")
                try:
                    assert Held.entered.wait(3)
                    queued = pool.submit(call, port, ALPHA, "queued", "left__search")
                    wait(lambda: metrics(port)["mcpguard_proxy_queued_requests"] == 1)
                    write(candidate, {**initial, "config_version": "valid-rotation", "authorization": next_auth})
                    change(port, pid, signal.SIGHUP, "published")
                    for future in (current, queued):
                        reply, body = future.result(timeout=4)
                        assert reply == 403 and body["error"]["data"]["reason"] == "principal_authorization_revoked"
                    assert Held.business == ["running"]
                    try:
                        assert parse_event(stream) is None, "Revoked subscription received another notification"
                    except (IncompleteRead, ConnectionResetError):
                        pass
                finally:
                    Held.resume.set()
            assert rpc(port, ALPHA, "server/discover", "revoked")[0] == 401
            status, new_catalog = rpc(port, ROTATED, "tools/list", "rotated-scope")
            assert status == 200 and [tool["name"] for tool in new_catalog["result"]["tools"]] == ["right__search"]
            assert call(port, ROTATED, "stale-ticket", "right__search", requestState=token)[0] == 400
            assert [row[0] for row in Right.business] == ["old-ticket"]
            with listen(port, "new-subscription-denied", ROTATED) as denied:
                assert denied.status == 403
            status, unaffected = call(port, BETA, "other-principal", "right__search")
            assert status == 200
            assert call(port, BETA, "other-resumes", "right__search", requestState=unaffected["result"]["requestState"])[0] == 200
            change(port, pid, signal.SIGUSR1, "rejected")
            assert rpc(port, ALPHA, "server/discover", "rollback-blocked")[0] == 401
        with gateway_process(str(binary), env=env) as port:
            assert rpc(port, ALPHA, "server/discover", "after-restart")[0] == 401
            assert rpc(port, ROTATED, "server/discover", "restored-authorization")[0] == 200

    report = {"gateway_sha256": digest(binary), "rejected_invalid_publications": 2,
              "inflight_403": True, "queued_403": True, "queued_business_dispatches": 0,
              "old_subscription_closed": True, "other_principal_completed": True,
              "stale_ticket_denied": True, "rollback_cannot_restore_revoked_credential": True,
              "authorization_persisted_over_restart": True}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {file.name: digest(file) for file in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s2-live-auth-proof-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output)
