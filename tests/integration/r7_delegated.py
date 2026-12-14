"""Independent two-gateway authorization and service-boundary holdouts on loopback."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
from secrets import token_hex, token_urlsafe
import shutil
import socket
import subprocess
import sys
import tempfile
from uuid import uuid4

from m1 import gateway_process
from agents.deterministic import exchange, message
from m4 import env_for
from s2_principals import principal, write
from servers.documents import DocumentsHandler
from tools.r7_attribution import EVENTS, WHITELIST
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_admin import ADMIN, finish, request
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins

ROOT = Path(__file__).resolve().parents[2]
CLASSIFIER = ("r7_attribution", "l4_decision_sites", "o7_spool", "trace_report", "fault_diagnosis")
SEEDS = {"development": 687709, "complete": 724901, "censored": 724903, "silent": 724907}
CASES = ("healthy", "business", "http", "arguments", "output", "catalog", "transport", "revoked")


def plan(window, rng):
    roles = 1 if window == "development" else 2
    cases = CASES + (("perimeter",) if window in ("development", "complete") else ())
    pairs = [(role, kind) for role in range(roles) for kind in cases]
    if window == "silent":
        pairs = [(n % 2, kind) for n, kind in enumerate(cases)]
    rng.shuffle(pairs)
    pairs.sort(key=lambda item: item[1] == "revoked")
    loss = ["source", "terminal", "handoff", "support"] * 4 if window == "censored" else [None] * len(pairs)
    rng.shuffle(loss)
    return {uuid4().hex: {"role": role, "case": kind, "loss": gap}
            for (role, kind), gap in zip(pairs, loss, strict=True)}


def invoke(port, token, route, trace, parent, query):
    rpc = message("tools/call", trace, name=route + "__search", arguments={"query": query})
    rpc["params"]["_meta"]["io.modelcontextprotocol/clientInfo"]["name"] = "untrusted-role"
    rpc["params"]["_meta"]["mcp.tenant.id"] = "untrusted-tenant"
    status, response = exchange(port, rpc, {"Authorization": "Bearer " + token,
                                           "traceparent": f"00-{trace}-{parent}-01"})
    assert response["id"] == trace and response["jsonrpc"] == "2.0"
    return {"http": status, "is_error": response.get("result", {}).get("isError") is True,
            "reason": response.get("error", {}).get("data", {}).get("reason")}


class Service(DocumentsHandler):
    def dispatch(self, rpc):
        key = rpc["id"]
        case = self.server.cases.get(key, {}).get("case")
        self.server.records[key].append(rpc["method"])
        if rpc["method"] == "tools/list":
            if case == "catalog":
                self.reply(key, result={"tools": [{"name": "search", "description": "Different revision",
                    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}}]})
                return
            return super().dispatch(rpc)
        if case == "transport":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        elif case == "http":
            self.reply(key, status=503, error={"code": -32002, "message": "Unavailable"})
        else:
            value = "withheld-value" if case == "output" else "ordinary"
            self.reply(key, result={"content": [{"type": "text", "text": value}], "isError": case == "business"})


class Delegate(DocumentsHandler):
    def dispatch(self, rpc):
        if rpc["method"] == "tools/list":
            return super().dispatch(rpc)
        server = self.server
        _, trace, parent, _ = self.headers["traceparent"].split("-")
        assert trace == rpc["id"] and self.headers["traceparent"] == rpc["params"]["_meta"]["traceparent"]
        outgoing = token_hex(8)
        server.links[trace].append({"trace": trace, "from": parent, "to": outgoing, "route": server.route})
        result = invoke(server.worker, server.credential, server.resource, trace, outgoing, rpc["params"]["arguments"]["query"])
        server.results[trace] = result
        self.reply(trace, result={"content": [{"type": "text", "text": "delegate returned"}],
                                  "isError": result["http"] != 200 or result["is_error"]})


def endpoint(stack, handler, **settings):
    from http.server import ThreadingHTTPServer
    from u9_telemetry_backoff import start_collector

    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False))
    server.server_bind()
    vars(server).update(settings)
    start_collector(server, stack)
    return server.server_port


def gateway(stack, binary, root, routes, bindings, tokens, policy, audit, control=False):
    root.mkdir()
    instance = bindings[0]["identity"][0]
    generation = bindings[0]["identity"][3]
    tools = [item["resource"] + "__search" for item in bindings]
    actors = [principal(bind["identity"][2], bind["identity"][1], token, [name], False)
              for bind, token, name in zip(bindings, tokens, tools, strict=True)]
    write(root / "routes.json", {"schema_version": 2, "config_version": "active", "upstreams": routes,
          "authorization": {"authorization_generation": generation, "principals": actors}})
    write(root / "policy.json", {"rules": policy})
    db = root / "pins.sqlite"
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_INSTANCE_ID": instance,
           "MCPGUARD_POLICY": str(root / "policy.json"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_BASELINES": str(db),
           "MCPGUARD_ROUTE_CONFIG": str(root / "routes.json")}
    if audit:
        env["MCPGUARD_TRACE_LOG"] = str(root / "audit.jsonl")
    admin = None
    if control:
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            admin = reserved.getsockname()[1]
        write(root / "revocations.json", [tools[0]])
        env.update(MCPGUARD_REVOKE=str(root / "revocations.json"), MCPGUARD_ADMIN_PORT=str(admin),
                   MCPGUARD_ADMIN_TOKEN=ADMIN, MCPGUARD_ROUTE_STATE=str(root / "routes.sqlite"),
                   MCPGUARD_ROUTE_RELOAD=str(root / "routes.json"))
    port = stack.enter_context(gateway_process(str(binary), env=env, stderr=subprocess.DEVNULL))
    approved = set()
    bootstrap = []
    for tool, token in zip(tools, tokens, strict=True):
        auth = {"Authorization": "Bearer " + token}
        existing = pins(db, "@registry/" + tool, 0)
        if tool not in approved:
            status, body = exchange(port, message("tools/list", uuid4().hex), auth)
            assert status == 200 and not body["result"]["tools"]
            pending = pins(db, "@registry/" + tool, 0)[1]
            assert pending
            approval(str(binary), db, tool, pending)
            assert pins(db, "@registry/" + tool, 0) == (pending, None)
            approved.add(tool)
        status, body = exchange(port, message("tools/list", uuid4().hex), auth)
        assert status == 200 and [item["name"] for item in body["result"]["tools"]] == [tool]
        bootstrap.append({"visible": tool, "prior_pin": existing})
    return port, admin, bootstrap


def measure(binary, root, output, window, cases):
    tenants = ["t" + token_hex(4) for _ in range(2)]
    routes = ["r" + token_hex(4) for _ in tenants]
    resource = "r" + token_hex(4)
    tokens = [token_urlsafe(32) for _ in range(4)]

    def registry(names):
        instance, generation = "g" + token_hex(4), "v" + token_hex(4)
        return [{"identity": [instance, tenant, "p" + token_hex(4), generation, 2], "resource": name}
                for name, tenant in zip(names, tenants, strict=True)]

    planners, workers = registry(routes), registry([resource, resource])
    links, service, delegated, observations, scopes = defaultdict(list), defaultdict(list), {}, {}, {}
    with ExitStack() as stack:
        peer = endpoint(stack, Service, cases=cases, records=service)
        worker, admin, inner_ready = gateway(stack, binary, root / "inner", [entry(resource, peer)], workers, tokens[2:],
            [{"id": "before", "scope": "arguments", "action": "DENY", "pattern": "^stop-here$"},
             {"id": "after", "scope": "output", "action": "DENY", "pattern": "^withheld-value$"}],
            window != "silent", control=True)
        parents = [entry(name, endpoint(stack, Delegate, worker=worker, credential=tokens[2 + role],
                         route=name, resource=resource, links=links, results=delegated)) for role, name in enumerate(routes)]
        planner, _, outer_ready = gateway(stack, binary, root / "outer", parents, planners, tokens[:2],
            [{"id": "local", "scope": "arguments", "action": "DENY", "pattern": "^local-only$"}], True)
        write(output / "bootstrap.json", {"inner": inner_ready, "outer": outer_ready})
        status, state = request(admin, "/state")
        assert status == 200 and state["revoked_tools"] == 0
        database, tool = root / "inner" / "pins.sqlite", resource + "__search"
        known = pins(database, "@registry/" + tool, 0)[0]
        recovery = []
        for trace, item in cases.items():
            role, kind, parent = item["role"], item["case"], token_hex(8)
            if kind == "revoked" and not state["revoked_tools"]:
                state = finish(admin, "/revoke", "published")
                assert state["revoked_tools"] == 1 and state["instance_id"] == workers[role]["identity"][0]
            control = {key: state[key] for key in ("instance_id", "revoked_tools", "authorization_generation",
                                                   "result", "completed", "submitted", "revocation_generation")}
            scopes[trace] = {"trace": trace, "parent": parent, "bindings": [planners[role], workers[role]],
                             "control": {**control, "sole_resource": resource}}
            query = {"arguments": "stop-here", "perimeter": "local-only"}.get(kind, "sample")
            outer = invoke(planner, tokens[role], routes[role], trace, parent, query)
            observed = {"outer": outer, "inner": delegated.get(trace), "requests": service[trace]}
            observations[trace] = observed
            if kind == "catalog":
                # Quarantine persists after reverting the descriptor. Reapprove only the original digest.
                if not delegated.get(trace) or delegated[trace].get("reason") != "definition_quarantined":
                    write(output / "incomplete.json", {"plan": cases, "observed": observations})
                    raise AssertionError("Catalog treatment did not reach the intended quarantine")
                probe = uuid4().hex
                status, _ = exchange(worker, message("tools/list", probe), {"Authorization": "Bearer " + tokens[2 + role]})
                assert status == 200 and known and pins(database, "@registry/" + tool, 0)[1] == known
                approval(str(binary), database, tool, known)
                assert pins(database, "@registry/" + tool, 0) == (known, None)
                recovery.append({"probe": probe, "digest": known})
    write(output / "truth.json", {"plan": cases, "observed": observations, "reapproval": recovery})
    sources = {}
    for directory, bindings in (("outer", planners), ("inner", workers)):
        audit = root / directory / "audit.jsonl"
        if window == "silent" and directory == "inner":
            assert not audit.exists()
            continue
        raw = audit.read_bytes()
        assert not any(secret.encode() in raw for secret in (*tokens, TOKEN, ADMIN))
        sources[bindings[0]["identity"][0]] = [row for row in read_rows([audit]) if row["trace_id"] in cases]
    write(output / "source.json", {"audits": sources, "links": links, "scopes": scopes})


def blind(source, cases, rng):
    inputs = []
    for trace, scope in source["scopes"].items():
        lost = cases[trace]["loss"]
        worker = scope["bindings"][1]["identity"][0]
        sources = {}
        for instance, rows in source["audits"].items():
            if instance == worker and lost == "source":
                continue
            observations = []
            for row in rows:
                if row["trace_id"] != trace or row["event"] not in EVENTS:
                    continue
                root = row["event"] == "mcp.gateway.receive"
                if instance == worker and ((lost == "terminal" and root) or (lost == "support" and not root)):
                    continue
                observations.append({**{k: row[k] for k in ("event", "trace_id", "span_id", "parent_span_id", "failed")},
                    "attributes": {k: value for k, value in row["attributes"].items() if k in WHITELIST}})
            rng.shuffle(observations)
            sources[instance] = observations
        links = source["links"].get(trace, []) if lost != "handoff" else []
        inputs.append({**scope, "channels": sources, "handoffs": links})
    rng.shuffle(inputs)
    return inputs


def diagnose(native, directory, rng, cases):
    source = json.loads((directory / "source.json").read_bytes())
    samples = blind(source, cases, rng)
    payload = json.dumps(samples)
    assert all(value not in payload for value in ("mcp.security.reason", "untrusted-role", "untrusted-tenant",
               "stop-here", "local-only", "withheld-value", "fault.", "is_error", "case", "loss"))
    write(directory / "blind.json", samples)
    isolated = native / "classifier"
    (isolated / "tools").mkdir(parents=True)
    for name in CLASSIFIER:
        shutil.copyfile(ROOT / "tools" / (name + ".py"), isolated / "tools" / (name + ".py"))
    result = subprocess.check_output([sys.executable, "-B", "-m", "tools.r7_attribution"], cwd=isolated,
                                     env={}, input=payload, text=True, timeout=10)
    write(directory / "predictions.json", json.loads(result))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("binary", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--window", required=True, choices=SEEDS)
    args = cli.parse_args()
    gateway_binary = args.binary.resolve(strict=True)
    args.output.mkdir()
    rng = Random(SEEDS[args.window])
    cases = plan(args.window, rng)
    frozen = {"window": args.window, "seed": SEEDS[args.window], "gateway": digest(gateway_binary),
              "protocol": digest(ROOT / "docs/r7-protocol.md"), "runner": digest(Path(__file__)),
              "scorer": digest(ROOT / "tools/r7_score.py"),
              "classifier": {name: digest(ROOT / "tools" / (name + ".py")) for name in CLASSIFIER}}
    write(args.output / "frozen.json", frozen)
    with tempfile.TemporaryDirectory(prefix="r7-") as tmp:
        measure(gateway_binary, Path(tmp), args.output, args.window, cases)
        diagnose(Path(tmp), args.output, rng, cases)
    print(json.dumps({"window": args.window, "workflows": len(cases)}))
