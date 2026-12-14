"""Observe overlapping approval, transport and publication faults on one full-security gateway."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection, IncompleteRead
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import signal
import sqlite3
import tempfile
from threading import Event
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from p1_otlp_spool import Receiver
from p3_mrtr_registry import Right
from p7_subscriptions import acknowledged, changed, listen, parse_event
from s2_principals import ALPHA, BETA, ROTATED, principal, write
from servers.operations import OperationsHandler
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN
from tools.spool_accounting import reconcile
from tools.v2_stream_experiment import digest
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u9_telemetry_backoff import metrics, start_collector


ADD = "operations__add"
SEARCH = "right__search"


class Operations(OperationsHandler):
    business = []
    preflight = []
    seen = {}
    closed = {name: Event() for name in ("cancel", "rotate", "timeout")}

    def fixture_reply(self, identity, method, params):
        if method == "tools/list":
            self.preflight.append(identity)
        if method != "tools/call":
            return super().fixture_reply(identity, method, params)
        self.business.append(identity)
        trace_id, span_id = self.headers["traceparent"].split("-")[1:3]
        observation = {"trace_id": trace_id, "span_id": span_id, "entered_ns": monotonic_ns(), "progress": []}
        self.seen[identity] = observation
        if identity != "timeout":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for sequence in range(1, 4 if identity == "complete" else 2):
                event = {"jsonrpc": "2.0", "method": "notifications/progress",
                         "params": {"progressToken": identity, "progress": sequence}}
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
                observation["progress"].append(sequence)
                if identity == "complete":
                    sleep(.03)
            if identity == "complete":
                total = sum(params["arguments"].values())
                final = {"jsonrpc": "2.0", "id": identity, "result": {
                    "resultType": "complete", "content": [], "structuredContent": {"total": total}}}
                self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")
                return
        self.connection.settimeout(5)
        try:
            assert self.connection.recv(1) == b""
        except ConnectionResetError:
            pass
        observation["eof_ns"] = monotonic_ns()
        self.closed[identity].set()


def verify(binary, output, native):
    configured, candidate, policy, rules, audit = (output / name for name in (
        "initial.json", "rotated.json", "policy.json", "mrtr.json", "gateway.jsonl"))
    db = native / "pins.sqlite"
    write(policy, {"rules": []})
    write(rules, {"tools": [{"tool": SEARCH, "pending": 4, "per_client": 2}]})
    trace_ids, events = {}, []
    start = monotonic_ns()

    def mark(name, **observed):
        events.append({"event": name, "elapsed_ns": monotonic_ns() - start, **observed})

    def auth(token, identity):
        trace = uuid4().hex
        trace_ids[identity] = trace
        return {"Authorization": "Bearer " + token, "traceparent": f"00-{trace}-1234567890abcdef-01"}

    with ExitStack() as stack:
        peer = stack.enter_context(documents_server(Operations))
        second = stack.enter_context(documents_server(Right))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
        collector.server_bind()
        collector.arrivals, collector.mode = [], "reject"
        start_collector(collector, stack)
        initial = {"schema_version": 2, "config_version": "baseline", "upstreams": [
            entry("operations", peer, "add"), entry("right", second)],
            "authorization": {"authorization_generation": "initial", "principals": [
                principal("alpha", "t1", ALPHA, [ADD, SEARCH], True),
                principal("beta", "t2", BETA, [SEARCH], True)]}}
        write(configured, initial)
        rotated = {"authorization_generation": "rotated", "principals": [
            {**principal("alpha", "t1", ROTATED, [SEARCH], False), "credential_generation": 3},
            initial["authorization"]["principals"][1]]}
        write(candidate, {**initial, "config_version": "updated", "authorization": rotated})
        env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_ROUTE_CONFIG": str(configured), "MCPGUARD_ROUTE_RELOAD": str(candidate),
               "MCPGUARD_ROUTE_STATE": str(native / "routes.sqlite"), "MCPGUARD_BASELINES": str(db),
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_METRICS": "on",
               "MCPGUARD_MRTR_CONFIG": str(rules), "MCPGUARD_SUBSCRIPTIONS": "on",
               "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL": str(native / "telemetry.db"),
               "MCPGUARD_OTLP_SPOOL_PROFILE": "diagnostic", "MCPGUARD_DEADLINE_MS": "4500"}
        write(output / "settings.json", {key: value for key, value in env.items()
              if key.startswith("MCPGUARD_") and key != "MCPGUARD_TOKEN"})
        port, pid = stack.enter_context(gateway_process(str(binary), env=env, include_pid=True))

        def rpc(token, identity, method="tools/call", **params):
            status, body = exchange(port, message(method, identity, **params), auth(token, identity))
            mark(identity, status=status)
            if status != 401:
                assert body["jsonrpc"] == "2.0" and body["id"] == identity, body
                assert ("result" in body) == (status == 200) and ("error" in body) == (status != 200), body
            return status, body

        def search(token, identity, **extra):
            return rpc(token, identity, name=SEARCH, arguments={"query": "same"}, **extra)

        def stream(context, identity):
            call = message("tools/call", identity, name=ADD, arguments={"left": 13, "right": 29})
            call["params"]["_meta"]["progressToken"] = identity
            client = context.enter_context(closing(HTTPConnection("127.0.0.1", port, timeout=4)))
            client.request("POST", "/mcp", json.dumps(call), {**auth(ALPHA, identity), "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION,
                "Mcp-Method": "tools/call", "Mcp-Name": ADD, "Connection": "close"})
            response = context.enter_context(closing(client.getresponse()))
            assert response.status == 200 and response.getheader("Content-Type").startswith("text/event-stream")
            return response

        def progress(response, identity, ordinal):
            event = parse_event(response)
            assert event["jsonrpc"] == "2.0" and event["method"] == "notifications/progress"
            assert event["params"]["progressToken"] == identity and event["params"]["progress"] == ordinal
            mark(identity + "-progress", sequence=ordinal)

        status, enrolled = rpc(ALPHA, "enroll", "tools/list")
        assert status == 200 and enrolled["result"]["tools"] == []
        for name in (ADD, SEARCH):
            approval(str(binary), db, name, pins(db, "@registry/" + name, 0)[1])
        assert {tool["name"] for tool in rpc(ALPHA, "authorized", "tools/list")[1]["result"]["tools"]} == {ADD, SEARCH}
        assert [tool["name"] for tool in rpc(BETA, "limited", "tools/list")[1]["result"]["tools"]] == [SEARCH]
        assert rpc(BETA, "denied-add", name=ADD, arguments={"left": 13, "right": 29})[0] == 403
        assert not Operations.business
        wait(lambda: metrics(port)["mcpguard_telemetry_export_error_total{reason=\"http\"}"] > 0)
        mark("collector-refusal-confirmed")

        with listen(port, "unchanged", BETA) as unaffected, listen(port, "old", ALPHA) as old:
            acknowledged(unaffected, "unchanged")
            acknowledged(old, "old")
            with ExitStack() as pending:
                progress(stream(pending, "cancel"), "cancel", 1)
                with closing(sqlite3.connect(db, timeout=0)) as lock:
                    lock.execute("BEGIN IMMEDIATE")
                    status, body = search(BETA, "locked")
                    assert status == 403 and body["error"]["data"]["reason"] == "baseline_unavailable"
                    assert not Right.business
                    assert metrics(port)["mcpguard_pin_worker_unavailable_total"] > 0
                    upstream_count = metrics(port)["mcpguard_upstream_requests"]
                    assert upstream_count == 1
                    mark("sqlite-lock-denied", stream_active=upstream_count)
                    lock.rollback()
            assert Operations.closed["cancel"].wait(1.5)
            wait(lambda: metrics(port)["mcpguard_proxy_cancelled_total"] == 1)
            mark("upstream-saw-cancel")

            with ExitStack() as complete:
                response = stream(complete, "complete")
                for ordinal in range(1, 4):
                    progress(response, "complete", ordinal)
                    sleep(.04)
                final = parse_event(response)
                assert final["jsonrpc"] == "2.0" and final["id"] == "complete"
                assert final["result"]["structuredContent"] == {"total": 42}
                assert final["result"]["_meta"]["io.mcpguard/contentTrust"] == "untrusted"
                assert parse_event(response) is None
                mark("complete-terminal", total=42)

            status, body = rpc(ALPHA, "timeout", name=ADD, arguments={"left": 13, "right": 29})
            assert status == 504 and Operations.closed["timeout"].wait(1)
            assert metrics(port)['mcpguard_response_reason_total{reason="upstream_timeout"}'] == 1
            mark("upstream-saw-timeout")
            status, pending = search(ALPHA, "pending")
            assert status == 200 and pending["result"]["resultType"] == "input_required"
            stale = pending["result"]["requestState"]
            assert search(BETA, "foreign", requestState=stale)[0] == 400
            with ExitStack() as interrupted:
                response = stream(interrupted, "rotate")
                progress(response, "rotate", 1)
                change(port, pid, signal.SIGHUP, "published")
                assert Operations.closed["rotate"].wait(1)
                for connection in (old, response):
                    try:
                        assert parse_event(connection) is None
                    except (IncompleteRead, ConnectionResetError):
                        pass
                changed(unaffected, "unchanged")
                mark("revocation-during-stream", old_subscription_ended=True, surviving_notification=True)
            assert rpc(ALPHA, "expired-credential", "server/discover")[0] == 401
            assert rpc(ROTATED, "narrowed", name=ADD, arguments={"left": 13, "right": 29})[0] == 403
            assert search(ROTATED, "invalidated", requestState=stale)[0] == 400
            assert [name for name, _ in Right.business] == ["pending"]
            collector.mode = "accept"
            mark("collector-recovery")
            status, first = search(BETA, "first")
            assert status == 200 and first["result"]["resultType"] == "input_required"
            ticket = first["result"]["requestState"]
            status, second_reply = search(BETA, "resumed", requestState=ticket)
            assert status == 200 and second_reply["result"]["structuredContent"] == {"continued": True}
            assert search(BETA, "duplicate", requestState=ticket)[0] == 400

        def drained():
            current = metrics(port)
            if any(current[key] for key in ZERO_AT_DRAIN):
                return None
            return current if current["mcpguard_telemetry_export_spans_delivered_total"] > 0 else None

        terminal = wait(drained, seconds=9)
        assert terminal["mcpguard_telemetry_spool_errors_total"] == 0
        accounting = reconcile(terminal)
        assert [name for name, _ in Right.business] == ["pending", "first", "resumed"]
        assert Operations.business == ["cancel", "complete", "timeout", "rotate"]
        assert all(name in Operations.preflight for name in Operations.business)

    audit_rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    for identity, outcome in (("cancel", "cancelled"), ("complete", "ok"), ("timeout", "timeout"), ("rotate", "cancelled")):
        related = [row for row in audit_rows if row["trace_id"] == trace_ids[identity]]
        [root] = [row for row in related if row["event"] == "mcp.gateway.receive"]
        children = [row for row in related if row["event"] == "mcp.upstream.request"]
        assert {row["parent_span_id"] for row in children} == {root["span_id"]}
        assert [row["attributes"]["mcp.transport.result"] for row in children] == ["ok", outcome], children
        assert root["attributes"]["mcp.client.id"] == "alpha"
        assert Operations.seen[identity]["trace_id"] == trace_ids[identity]
        assert Operations.seen[identity]["span_id"] == children[1]["span_id"]
        if outcome == "cancelled":
            assert root["attributes"]["mcp.response.termination"] == "interrupted"
            assert Operations.seen[identity]["progress"] == [1]
    received = [span for batch in collector.arrivals if batch["mode"] == "accept" for span in batch["spans"]]
    assert len(received) == terminal["mcpguard_telemetry_export_spans_delivered_total"]
    assert len({(span["traceId"], span["spanId"]) for span in received}) == len(received)
    assert any(row["mode"] == "reject" for row in collector.arrivals)
    assert any(span["traceId"] == trace_ids["resumed"] for span in received)
    write(output / "events.json", events)
    write(output / "peer.json", Operations.seen)
    write(output / "trace-ids.json", trace_ids)
    write(output / "terminal-metrics.json", terminal)
    write(output / "collector.json", collector.arrivals)
    write(output / "accounting.json", accounting)
    report = {"gateway_sha256": digest(binary), "security": "full", "operations_dispatched": Operations.business,
              "mrtr_dispatched": [name for name, _ in Right.business], "observed_catalog_reads": Operations.preflight,
              "synthetic_total": final["result"]["structuredContent"]["total"],
              "accepted_spans": len(received), "rejected_batches": sum(batch["mode"] == "reject" for batch in collector.arrivals),
              "observed_upstream_disconnects": sorted(key for key, event in Operations.closed.items() if event.is_set()),
              "active_at_end": {key: terminal[key] for key in ZERO_AT_DRAIN}}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l0-full-window-") as tmp:
        native = Path(tmp)
        output = args.output or native / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, native)
