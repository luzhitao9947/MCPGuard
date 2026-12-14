"""Verify authenticated principal scope over real catalog, MRTR and subscription traffic."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Event

from h2_telemetry_retention import wait
from m1 import documents_server, gateway_process
from m4 import env_for
from p3_mrtr_registry import Left, Right
from p7_subscriptions import acknowledged, listen
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from agents.deterministic import exchange, message
from tools.v2_stream_experiment import digest, tree_hash

ALPHA = "s2-test-alpha-separate-client-credential"
BETA = "s2-test-beta-separate-client-credential"
ROTATED = "s2-test-alpha-rotated-client-credential"


class QuotaPeer(Left):
    entered, release = Event(), Event()

    def dispatch(self, request):
        if request["method"] == "tools/call" and request["params"]["arguments"]["query"] == "quota-hold":
            self.business.append((request["id"], None))
            self.entered.set()
            assert self.release.wait(3)
            self.reply(request["id"], result={"content": []})
        else:
            super().dispatch(request)


def write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def principal(identity, tenant, token, tools, subscribes):
    return {"principal_id": identity, "tenant_id": tenant, "credential_sha256": sha256(token.encode()).hexdigest(),
            "credential_generation": 2, "allowed_tools": tools, "mrtr": True, "subscriptions": subscribes}


def run(binary, output, quota, rotate):
    paths, policies, mrtr, trace = (output / name for name in ("routes.json", "principals.json", "mrtr.json", "gateway.jsonl"))
    config = {"authorization_generation": "scope-11", "principals": [
        principal("analyst-a", "tenant-a", ALPHA, ["left__search", "right__search"], True),
        principal("analyst-b", "tenant-b", BETA, ["right__search"], False),
    ]}
    if quota:
        config["principals"][0]["max_outstanding"] = 1
    write(mrtr, {"tools": [{"tool": "right__search", "pending": 3, "per_client": 1}]})
    with (tempfile.TemporaryDirectory(prefix="mcpguard-s2-runtime-") as tmp,
          documents_server(QuotaPeer if quota else Left) as left,
          documents_server(Right) as right):
        native = Path(tmp)
        db, policy = native / "pins.sqlite", native / "policy.json"
        write(policy, {"rules": []})
        publish(paths, entry("left", left, catalog_cache_ms=500), entry("right", right, catalog_cache_ms=500))
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(paths), "MCPGUARD_PRINCIPALS_FILE": str(policies),
               "MCPGUARD_BASELINES": str(db), "MCPGUARD_POLICY": str(policy), "MCPGUARD_TRACE_LOG": str(trace),
               "MCPGUARD_MRTR_CONFIG": str(mrtr), "MCPGUARD_SUBSCRIPTIONS": "on"}
        duplicate = {"authorization_generation": "scope-11", "principals": [config["principals"][0]] * 2}
        write(policies, duplicate)
        rejected = subprocess.run([str(binary), "0"], env=env, timeout=20, capture_output=True)
        assert rejected.returncode and b"invalid_security_configuration" in rejected.stderr
        write(policies, config)
        with gateway_process(str(binary), env=env) as port:
            def request(token, method, identity, forged=False, **args):
                value = message(method, identity, **args)
                if forged:
                    value["params"]["_meta"]["io.modelcontextprotocol/clientInfo"]["name"] = "analyst-a"
                    value["params"]["_meta"]["mcp.tenant.id"] = "tenant-a"
                return exchange(port, value, {"Authorization": "Bearer " + token})

            assert request(ALPHA, "tools/list", "enroll")[0] == 200
            for tool in ("left__search", "right__search"):
                approval(str(binary), db, tool, pins(db, "@registry/" + tool, 0)[1])
            for token, allowed in ((ALPHA, {"left__search", "right__search"}), (BETA, {"right__search"}), (ALPHA, {
                    "left__search", "right__search"})):
                status, body = request(token, "tools/list", "visible")
                assert status == 200 and {tool["name"] for tool in body["result"]["tools"]} == allowed
            assert request(TOKEN, "tools/list", "metrics-only")[0] == 401
            for tool in ("left__search", "unregistered__search"):
                status, body = request(BETA, "tools/call", "forged", forged=True, name=tool, arguments={"query": "same"})
                assert status == 403 and body["error"]["data"]["reason"] == "tool_not_authorized"
            assert Left.business == []
            args = {"name": "right__search", "arguments": {"query": "same"}}
            status, body = request(ALPHA, "tools/call", "alpha-ticket", **args)
            assert status == 200
            ticket = body["result"]["requestState"]
            assert request(BETA, "tools/call", "cross-tenant", requestState=ticket, **args)[0] == 400
            assert request(ALPHA, "tools/call", "correct-owner", requestState=ticket, **args)[0] == 200
            assert [item[0] for item in Right.business] == ["alpha-ticket", "correct-owner"]
            with listen(port, "alpha-listen", ALPHA) as response:
                acknowledged(response, "alpha-listen")
            with listen(port, "beta-listen", BETA) as response:
                assert response.status == 403
            if quota:
                with ThreadPoolExecutor(1) as worker:
                    holding = worker.submit(request, ALPHA, "tools/call", "quota-holder",
                                            name="left__search", arguments={"query": "quota-hold"})
                    try:
                        assert QuotaPeer.entered.wait(2)
                        assert request(ALPHA, "tools/call", "quota-denied", **args)[0] == 503
                        assert all(item[0] != "quota-denied" for item in Right.business)
                        status, body = request(BETA, "tools/call", "other-tenant", **args)
                        assert status == 200
                        assert request(BETA, "tools/call", "other-tenant-resume",
                                       requestState=body["result"]["requestState"], **args)[0] == 200
                    finally:
                        QuotaPeer.release.set()
                    assert holding.result()[0] == 200
            if rotate:
                status, body = request(ALPHA, "tools/call", "before-rotation", **args)
                assert status == 200
                stale = body["result"]["requestState"]
                candidate = deepcopy(config)
                candidate["authorization_generation"] = "scope-12"
                candidate["principals"][0]["credential_sha256"] = sha256(ROTATED.encode()).hexdigest()
                candidate["principals"][0]["credential_generation"] = 3
                write(output / "principals-original.json", config)
                write(policies, candidate)
                assert request(ROTATED, "server/discover", "before-restart")[0] == 401
                assert request(ALPHA, "server/discover", "original-still-active")[0] == 200
            wait(lambda: '"tool_not_authorized"' in trace.read_text(encoding="utf-8"))
        if rotate:
            with gateway_process(str(binary), env=env) as port:
                assert request(ALPHA, "server/discover", "revoked-after-restart")[0] == 401
                assert request(ROTATED, "server/discover", "rotated-login")[0] == 200
                prior = len(Right.business)
                assert request(ROTATED, "tools/call", "stale-ticket", requestState=stale, **args)[0] == 400
                assert len(Right.business) == prior
            write(output / "principals-rotated.json", candidate)
            write(policies, config)
            with gateway_process(str(binary), env=env) as port:
                assert request(ROTATED, "server/discover", "rotated-after-rollback")[0] == 401
                assert request(ALPHA, "server/discover", "original-after-rollback")[0] == 200
    raw = trace.read_text(encoding="utf-8")
    assert all(token not in raw for token in (ALPHA, BETA, TOKEN, ROTATED))
    rows = [json.loads(line) for line in raw.splitlines()]
    observed = {row["attributes"]["mcp.tenant.id"] for row in rows if "mcp.tenant.id" in row["attributes"]}
    assert observed == {"tenant-a", "tenant-b"}
    denies = [row["attributes"] for row in rows if row["attributes"].get("mcp.security.reason") == "tool_not_authorized"]
    assert len(denies) == 2 and all(row["mcp.client.id"] == "analyst-b" and row["mcp.tenant.id"] == "tenant-b" and
                                  row["mcpguard.authorization.generation"] == "scope-11" for row in denies)
    if rotate:
        assert any(row["attributes"].get("mcpguard.authorization.generation") == "scope-12" and
                   row["attributes"].get("mcpguard.credential.generation") == 3 for row in rows)
    report = {"gateway_sha256": digest(binary), "audit_tenants": sorted(observed), "isolated_catalogs": True,
              "denied_tool_dispatches": 0, "cross_tenant_resumption_denied": True, "allowed_resumption_dispatched": True,
              "subscription_permissions_verified": True, "quota_isolation": quota, "restart_rotation_and_rollback": rotate}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {file.name: digest(file) for file in output.iterdir()}})
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--quota", action="store_true")
    cli.add_argument("--rotate", action="store_true")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="s2-principal-test-") as tmp:
        output = args.output or Path(tmp) / "results"
        output.mkdir()
        print(json.dumps(run(args.gateway.resolve(strict=True), output, args.quota, args.rotate)))
