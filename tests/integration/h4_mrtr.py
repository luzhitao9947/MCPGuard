"""Exercise the opt-in state-only continuation through the full security gateway."""
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_snapshot import write_version
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler

APPROVED_URL = "https://review.example.invalid/consent"


class Continuation(DocumentsHandler):
    opaque = "private-upstream-state"
    business = []
    accepted = []
    catalog_delay = 0
    received_state = []

    def dispatch(self, request):
        if request["method"] != "tools/call":
            time.sleep(self.catalog_delay)
            return super().dispatch(request)
        identity, params = request["id"], request["params"]
        self.business.append(identity)
        if "requestState" in params or "inputResponses" in params:
            upstream_state = params.get("requestState")
            assert upstream_state is None or upstream_state == self.opaque
            self.received_state.append(upstream_state)
            if "inputResponses" in params:
                self.accepted.append(params["inputResponses"])
            self.reply(identity, result={"content": [], "structuredContent": {"continued": True}})
            return
        result = {"resultType": "input_required", "requestState": self.opaque}
        query = params["arguments"]["query"]
        if query in ("with-input-requests", "stateless-form", "mixed-inputs", "oversize-inputs"):
            result["inputRequests"] = {"confirm": {"method": "elicitation/create", "params": {
                "mode": "form", "message": "Synthetic local confirmation", "requestedSchema": {"type": "object",
                "additionalProperties": False, "required": ["confirmed"], "properties": {"confirmed": {"type": "boolean"}}}}}}
            if query == "stateless-form":
                result.pop("requestState")
            if query == "oversize-inputs":
                result["inputRequests"] = {f"confirm-{i}": result["inputRequests"]["confirm"] for i in range(5)}
        if query == "mixed-inputs":
            result["inputRequests"]["review"] = {"method": "elicitation/create", "params": {"mode": "url",
                "message": "Synthetic local review", "url": APPROVED_URL}}
        if query in ("with-approved-url", "with-other-url"):
            result.pop("requestState")
            result["inputRequests"] = {"review": {"method": "elicitation/create", "params": {"mode": "url",
                "message": "Synthetic local review", "url": APPROVED_URL if query == "with-approved-url" else APPROVED_URL + "/other"}}}
        self.send_json_rpc(identity, result)

    def send_json_rpc(self, identity, result):
        payload = json.dumps({"jsonrpc": "2.0", "id": identity, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def verify(binary, directory, upstream, operations):
    start, candidate, routes, pins_db, policy = (directory / name for name in
        ("start.json", "candidate.json", "routes.sqlite", "pins.sqlite", "policy.json"))
    bindings = (entry("docs", upstream, "search"), entry("ops", operations, "add"))
    write_version(start, "A", *bindings)
    write_version(candidate, "B", *bindings)
    policy.write_text('{"rules":[]}', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(start), "MCPGUARD_ROUTE_RELOAD": str(candidate),
           "MCPGUARD_ROUTE_STATE": str(routes), "MCPGUARD_BASELINES": str(pins_db), "MCPGUARD_POLICY": str(policy),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on",
           "MCPGUARD_MRTR_TOOL": "docs__search", "MCPGUARD_MRTR_TTL_MS": "400"}
    Continuation.business.clear()
    Continuation.accepted.clear()
    Continuation.received_state.clear()
    for invalid in ("http://review.example.invalid/consent", "https://review.example.invalid/consent?sample=1",
                    "https://fixture@review.example.invalid/consent", "https://review.example.invalid/consent#sample"):
        blocked = subprocess.run([binary, "0"], env={**env, "MCPGUARD_MRTR_URL": invalid}, capture_output=True, timeout=5)
        assert blocked.returncode and b"approved HTTPS URL" in blocked.stderr
    with gateway_process(binary, env=env, include_pid=True) as (port, pid):
        def call(identity, query="status", token=TOKEN, **fields):
            args = {"name": "docs__search", "arguments": {"query": query}, **fields}
            return exchange(port, message("tools/call", identity, **args), {"Authorization": "Bearer " + token})

        def handle(identity):
            status, reply = call(identity)
            assert status == 200 and reply["id"] == identity and reply["result"]["resultType"] == "input_required", reply
            returned = reply["result"]["requestState"]
            assert len(returned) == 32 and Continuation.opaque not in str(reply)
            return returned

        assert exchange(port, message("tools/list", "discover"), {"Authorization": "Bearer " + TOKEN})[0] == 200
        approval(binary, pins_db, "docs__search", pins(pins_db, "@registry/docs__search", 0)[1])
        token = handle("initial")
        assert call("initial", requestState=token)[0] == 400
        assert call("person", token="other-fixture-token-with-length", requestState=token)[0] == 401
        assert call("arguments", "different", requestState=token)[0] == 400
        assert call("forged", requestState="0" * 32)[0] == 400
        status, reply = call("resume", requestState=token)
        assert status == 200 and reply["result"]["structuredContent"]["continued"], (status, reply, Continuation.business)
        assert call("replay", requestState=token)[0] == 400
        overdue = handle("expiry")
        time.sleep(0.45)
        assert call("expired", requestState=overdue)[0] == 400
        preflight = handle("preflight-expiry")
        Continuation.catalog_delay = 0.45
        try:
            assert call("late-after-preflight", requestState=preflight)[0] == 403
        finally:
            Continuation.catalog_delay = 0
        invalidated = handle("publish")
        change(port, pid, signal.SIGHUP, "published")
        assert call("new-version", requestState=invalidated)[0] == 400
        assert call("unsupported-inputs", "with-input-requests")[0] == 502
        assert Continuation.business == ["initial", "resume", "expiry", "preflight-expiry", "publish", "unsupported-inputs"]

    with gateway_process(binary, env={**env, "MCPGUARD_MRTR_FORMS": "on", "MCPGUARD_MRTR_TTL_MS": "2000"}) as port:
        def form(identity, capable=True, **params):
            call = message("tools/call", identity, name="docs__search", arguments={"query": "with-input-requests"}, **params)
            if capable:
                call["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"] = {"elicitation": {"form": {}}}
            return exchange(port, call, {"Authorization": "Bearer " + TOKEN})

        assert form("no-form-capability", capable=False)[0] == 502
        status, reply = form("ask-form")
        assert status == 200 and set(reply["result"]["inputRequests"]) == {"confirm"}
        state = reply["result"]["requestState"]
        assert Continuation.opaque not in str(reply)
        invalid = {"confirm": {"action": "accept", "content": {"confirmed": "yes"}}}
        valid = {"confirm": {"action": "accept", "content": {"confirmed": True}}}
        assert form("wrong-schema", requestState=state, inputResponses=invalid)[0] == 400
        assert form("unadvertised-answer", capable=False, requestState=state, inputResponses=valid)[0] == 403
        assert form("accepted-answer", requestState=state, inputResponses=valid)[0] == 200
        assert form("replayed-answer", requestState=state, inputResponses=valid)[0] == 400
        assert Continuation.accepted == [valid]

    with gateway_process(binary, env={**env, "MCPGUARD_MRTR_FORMS": "on", "MCPGUARD_MRTR_URL": APPROVED_URL,
                                      "MCPGUARD_MRTR_TTL_MS": "2000"}) as port:
        def input_call(identity, query, mode, **params):
            call = message("tools/call", identity, name="docs__search", arguments={"query": query}, **params)
            modes = (mode,) if isinstance(mode, str) else mode
            call["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"] = {"elicitation": {m: {} for m in modes}}
            return exchange(port, call, {"Authorization": "Bearer " + TOKEN})

        assert input_call("wrong-destination", "with-other-url", "url")[0] == 502
        assert input_call("url-unadvertised", "with-approved-url", "form")[0] == 502
        status, offered = input_call("url-offer", "with-approved-url", "url")
        assert status == 200 and offered["result"]["inputRequests"]["review"]["params"]["url"] == APPROVED_URL
        state = offered["result"]["requestState"]
        answer = {"review": {"action": "accept"}}
        assert input_call("url-extraneous", "with-approved-url", "url", requestState=state,
                          inputResponses={"review": {"action": "accept", "content": {}}})[0] == 400
        assert input_call("url-switched-mode", "with-approved-url", "form", requestState=state, inputResponses=answer)[0] == 400
        assert input_call("url-resume", "with-approved-url", "url", requestState=state, inputResponses=answer)[0] == 200
        assert Continuation.received_state[-1] is None and Continuation.accepted[-1] == answer
        assert input_call("url-replay", "with-approved-url", "url", requestState=state, inputResponses=answer)[0] == 400
        status, offered = input_call("form-without-state", "stateless-form", "form")
        assert status == 200 and len(offered["result"]["requestState"]) == 32
        assert input_call("stateless-resume", "stateless-form", "form", requestState=offered["result"]["requestState"],
                          inputResponses=valid)[0] == 200
        assert Continuation.received_state[-1] is None
        modes = ("form", "url")
        assert input_call("too-many-inputs", "oversize-inputs", modes)[0] == 502
        assert input_call("missing-url-capability", "mixed-inputs", "form")[0] == 502
        status, offered = input_call("mixed", "mixed-inputs", modes)
        assert status == 200 and set(offered["result"]["inputRequests"]) == {"confirm", "review"}
        ticket = offered["result"]["requestState"]
        combined = {**valid, **answer}
        assert input_call("missing-answer", "mixed-inputs", modes, requestState=ticket, inputResponses=valid)[0] == 400
        assert input_call("unknown-answer", "mixed-inputs", modes, requestState=ticket,
                          inputResponses={**valid, "unknown": answer["review"]})[0] == 400
        assert input_call("lost-capability", "mixed-inputs", "form", requestState=ticket, inputResponses=combined)[0] == 400
        assert input_call("mixed-accepted", "mixed-inputs", modes, requestState=ticket, inputResponses=combined)[0] == 200
        assert Continuation.accepted[-1] == combined
        assert input_call("mixed-replay", "mixed-inputs", modes, requestState=ticket, inputResponses=combined)[0] == 400


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, documents_server(Continuation) as docs, documents_server(OperationsHandler) as ops:
        verify(sys.argv[1], Path(temp), docs, ops)
    print("State-only MRTR, changing wire IDs, replay, expiry and snapshot invalidation verified")
