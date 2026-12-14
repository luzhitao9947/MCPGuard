"""Use a shared, reproducible local MCP offer plan for capacity and scheduling comparisons."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import sqlite3
from statistics import quantiles
import tempfile
from threading import BoundedSemaphore, Lock
from time import monotonic_ns, sleep
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, exchange, message
from h2_telemetry_retention import wait
from l3_collector import MeasuredReceiver, delivery_counts
from m4 import env_for
from p7_subscriptions import acknowledged, listen, parse_event
from s2_principals import ALPHA, BETA, principal
from s4_open_loop import write
from s11_saturation import Receiver, TELEMETRY_PENDING
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.l1_checkpoints import MAX_OFFERS, OfferJournal, verify_journal
from tools.s11_semantic_acceptance import require_result
from tools.spool_accounting import PREFIX, reconcile
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u9_telemetry_backoff import metrics, start_collector


def schedule(rates, seconds, mix, burst, seed, tail_ms):
    rng = Random(seed)
    plan = []
    for step, rate in enumerate(rates):
        for offset in range(seconds):
            kinds = [mix[(len(plan) + i) % len(mix)] for i in range(rate)]
            rng.shuffle(kinds)
            for index, kind in enumerate(kinds):
                planned_ns = (step * seconds + offset) * 10**9 + (index // burst * burst) * 10**9 // rate
                delay = tail_ms if kind == "slow" and rng.random() < .1 else 0
                plan.append({"id": len(plan), "kind": kind, "step": step, "planned_ns": planned_ns,
                             "actor": len(plan) % 2, "extra_ms": delay})
    return plan


def request(case):
    if case["kind"] == "catalog":
        return message("tools/list", case["id"])
    if case["kind"] == "slow":
        return message("tools/call", case["id"], name="documents__search", arguments={"query": "闸门"})
    rpc = message("tools/call", case["id"], name="operations__add", arguments={"left": 13, "right": 29})
    if case["kind"] in {"stream", "cancel"}:
        rpc["params"]["_meta"]["progressToken"] = f"progress-{case['id']}"
    return rpc


def semantic_success(kind, result):
    if kind == "slow":
        return [row["id"] for row in result["structuredContent"]["hits"]] == ["DOC-001"]
    if kind in {"fast", "stream"}:
        return type(result["structuredContent"]["total"]) is int and result["structuredContent"]["total"] == 42
    return sorted(item["name"] for item in result["tools"]) == ["documents__search", "operations__add"]


def read_stream(response, row, planned, settings):
    for sequence in range(1, 5):
        event = parse_event(response)
        if not event or event.get("jsonrpc") != "2.0" or event.get("method") != "notifications/progress":
            raise ValueError("invalid SSE progress")
        params = event["params"]
        if params.get("progressToken") != f"progress-{row['id']}" or type(params.get("progress")) is not int or params["progress"] != sequence:
            raise ValueError("wrong SSE progress token or sequence")
        if settings.full and params.get("_meta", {}).get("io.mcpguard/contentTrust") != "untrusted":
            raise ValueError("missing security metadata on streamed progress")
        if sequence == 1:
            row["first_progress_us"] = (monotonic_ns() - planned) // 1000
            if row["kind"] == "cancel":
                row["client"] = "cancel_after_progress"
                return None
        if settings.consumer_ms:
            sleep(settings.consumer_ms / 1000)
    terminal = parse_event(response)
    if not terminal or parse_event(response) is not None:
        raise ValueError("missing or multiple SSE terminal frames")
    row["final_event_us"] = (monotonic_ns() - planned) // 1000
    return terminal


def exchange_case(port, case, planned, settings):
    sent = monotonic_ns()
    row = {"id": case["id"], "kind": case["kind"], "step": case["step"], "actor": case["actor"], "sent": False,
           "status": None, "rpc_success": False, "semantic_success": False, "client": "transport_error",
           "schedule_lag_us": (sent - planned) // 1000}
    rpc = request(case)
    token = (ALPHA, BETA)[case["actor"]] if settings.full else TOKEN
    headers = {"Authorization": "Bearer " + token, "MCP-Protocol-Version": VERSION, "Mcp-Method": rpc["method"],
               "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if "name" in rpc["params"]:
        headers["Mcp-Name"] = rpc["params"]["name"]
    if settings.phase_audit:
        row["trace_id"] = uuid4().hex
        headers["traceparent"] = f"00-{row['trace_id']}-1234567890abcdef-01"
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=settings.deadline_ms / 1000 + 2)) as conn:
            if settings.phase_audit:
                begin = monotonic_ns()
                conn.connect()
                row["client_connect_us"] = (monotonic_ns() - begin) // 1000
            conn.request("POST", "/mcp", json.dumps(rpc), headers)
            row["sent"] = True
            response = conn.getresponse()
            row.update(status=response.status, reason=response.getheader("Mcpguard-Reason"),
                       queue_us=response.getheader("Mcpguard-Queue-Us"), upstream_us=response.getheader("Mcpguard-Upstream-Us"))
            with closing(response):
                media = response.getheader("Content-Type", "").split(";")[0]
                if case["kind"] in {"cancel", "stream"} and response.status == 200:
                    if media != "text/event-stream":
                        raise ValueError("expected SSE")
                    decoded = read_stream(response, row, planned, settings)
                else:
                    raw = response.read()
                    if media != "application/json":
                        raise ValueError("unexpected media")
                    decoded = json.loads(raw)
            if row["client"] != "cancel_after_progress":
                row["client"] = "answered"
            if response.status == 200 and row["client"] == "answered":
                row["rpc_success"] = (isinstance(decoded, dict) and decoded.get("jsonrpc") == "2.0" and
                    type(decoded.get("id")) is int and decoded["id"] == case["id"] and
                    isinstance(decoded.get("result"), dict) and "error" not in decoded)
                result = require_result(decoded, case["id"])
                row["semantic_success"] = semantic_success(case["kind"], result)
    except (OSError, HTTPException):
        pass
    except (ValueError, KeyError, TypeError):
        row["client"] = "invalid_response"
    row["offer_to_result_us"] = (monotonic_ns() - planned) // 1000
    row["deadline_success"] = row["semantic_success"] and row["offer_to_result_us"] <= settings.deadline_ms * 1000
    return row


def summarize(rows, seconds):
    correct = [row["offer_to_result_us"] for row in rows if row.get("semantic_success")]
    tails = quantiles(correct, n=100, method="inclusive") if len(correct) >= 2 else None
    return {"offered": len(rows), "sent": sum(row["sent"] for row in rows),
            "http_200": sum(row.get("status") == 200 for row in rows),
            "rpc_success": sum(row.get("rpc_success", False) for row in rows),
            "semantic_success": len(correct), "goodput_per_s": len(correct) / seconds,
            "deadline_success": sum(row.get("deadline_success", False) for row in rows),
            "client": dict(Counter(row["client"] for row in rows)),
            "http": dict(Counter(str(row["status"]) for row in rows if row.get("status") is not None)),
            "rejections": dict(Counter(row.get("reason") or "unspecified" for row in rows if row.get("status") == 503)),
            "success_p95_us": tails[94] if tails else None, "success_p99_us": tails[98] if tails else None}


def attach_phases(rows, audit):
    by_trace = {row["trace_id"]: row for row in rows if "trace_id" in row}
    if len(by_trace) != sum("trace_id" in row for row in rows):
        raise ValueError("Repeated trace ID in offer plan")
    seen = set()
    with audit.open(encoding="utf-8") as stream:
        for line in stream:
            span = json.loads(line)
            row = by_trace.get(span["trace_id"])
            if row is None:  # enrollment and subscription setup
                continue
            identity = span["trace_id"], span["span_id"]
            if identity in seen:
                raise ValueError("Repeated span in request timings")
            seen.add(identity)
            attrs = span["attributes"]
            timing = {"span_id": span["span_id"], "event": span["event"], "duration_us": span["duration_us"],
                      "failed": span["failed"]}
            if span["event"] == "mcp.upstream.request":
                timing.update(server=attrs["mcp.upstream.name"], method=attrs["mcp.method"],
                              connect_us=attrs.get("mcp.transport.connect_us"),
                              first_byte_us=attrs.get("mcp.first_byte_us"))
            row.setdefault("phases", []).append(timing)
    missing = 0
    for row in by_trace.values():
        roots = sum(event["event"] == "mcp.gateway.receive" for event in row.get("phases", []))
        if roots > 1:
            raise ValueError("More than one gateway terminal per offer")
        missing += int(row["sent"] and not roots)
    return {"matched_spans": len(seen), "sent_without_terminal": missing}


def window(binary, output, plan, settings, mode):
    output.mkdir()
    behavior = getattr(settings, "collector", None)
    reference = getattr(settings, "reference_23", None)
    wire_limit = getattr(settings, "wire_bytes", None)
    replay = None
    dispatch = []
    gate = Lock()

    def service(server, rpc_id, method, delay):
        start = monotonic_ns()
        if method == "tools/call":
            sleep((delay + plan[rpc_id]["extra_ms"]) / 1000)
        with gate:
            dispatch.append({"server": server, "id": rpc_id, "method": method,
                             "service_delay_us": (monotonic_ns() - start) // 1000})

    class Slow(DocumentsHandler):
        def dispatch(self, rpc):
            service("documents", rpc["id"], rpc["method"], settings.slow_ms)
            super().dispatch(rpc)

    class Fast(OperationsHandler):
        def fixture_reply(self, request_id, method, params):
            service("operations", request_id, method, settings.fast_ms)
            if method == "tools/call" and "progressToken" in params["_meta"]:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for sequence in range(1, 5):
                        data = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                            "progressToken": params["_meta"]["progressToken"], "progress": sequence}}
                        self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
                        if plan[request_id]["kind"] == "cancel":
                            self.connection.settimeout(2)
                            if self.connection.recv(1):
                                raise ValueError("unexpected upstream data during cancellation")
                            return
                        sleep(settings.producer_ms / 1000)
                    final = {"jsonrpc": "2.0", "id": request_id, "result": {"resultType": "complete",
                             "content": [], "structuredContent": {"total": sum(params["arguments"].values())}}}
                    self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            super().fixture_reply(request_id, method, params)

    env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_METRICS": "on",
           "MCPGUARD_MAX_ACTIVE": str(settings.active), "MCPGUARD_MAX_QUEUE": str(settings.queue),
           "MCPGUARD_DOCUMENTS_ACTIVE": str(settings.slow_slots), "MCPGUARD_OPERATIONS_ACTIVE": str(settings.fast_slots),
           "MCPGUARD_QUEUE_POLICY": mode, "MCPGUARD_QUEUE_MS": str(settings.queue_ms),
           "MCPGUARD_DEADLINE_MS": str(settings.deadline_ms)}
    rows, pending = [], []
    slots = BoundedSemaphore(settings.clients)
    with ExitStack() as stack:
        slow = stack.enter_context(documents_server(Slow))
        fast = stack.enter_context(documents_server(Fast))
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="l1-scope-")))
        if settings.phase_audit:
            env["MCPGUARD_TRACE_LOG"] = str(output / "timings.jsonl")
        if settings.fault_delay_ms:
            plan_file = output / "fault.json"
            write(plan_file, {"seed": settings.seed, "rules": [{"id": "delay-observation", "tool": "documents__search",
                  "direction": "request", "action": "delay", "value": settings.fault_delay_ms}]})
            env.update(MCPGUARD_FAULTS="on", MCPGUARD_FAULT_CONFIG=str(plan_file))
        if settings.telemetry != "off":
            handler = MeasuredReceiver if behavior else Receiver
            collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler, bind_and_activate=False))
            collector.server_bind()
            collector.available, collector.totals, collector.lock, collector.wire_hash = True, Counter(), Lock(), sha256()
            if behavior:
                collector.behavior, collector.history, collector.attempts = behavior, [], 0
                collector.duration_ns = settings.seconds * len(settings.rates) * 10**9
                collector.origin_ns = None
                env.update(MCPGUARD_OTLP_SPOOL_EXPORT=settings.spool_export,
                           MCPGUARD_OTLP_SPOOL_WIRE_GROUPS=str(settings.wire_groups),
                           MCPGUARD_OTLP_SPOOL_WIRE_POLICY=settings.wire_policy)
                if wire_limit is not None:
                    collector.byte_limit, collector.epoch, collector.active, collector.peak = wire_limit, 1, 0, 0
                    env.update(MCPGUARD_OTLP_SPOOL_WIRE_BYTES=str(wire_limit), MCPGUARD_OTLP_SPOOL_ROWS="128",
                               MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB="512", MCPGUARD_OTLP_SPOOL_DATABASE_KIB="2048")
            start_collector(collector, stack)
            env.update(MCPGUARD_OTLP_PORT=str(collector.server_port), MCPGUARD_OTLP_SPOOL=str(scratch / "spool.sqlite"),
                       MCPGUARD_OTLP_SPOOL_PROFILE=settings.telemetry)
        if settings.full:
            routes, auth, policy = (output / name for name in ("routes.json", "principals.json", "policy.json"))
            baseline = scratch / "pins.sqlite"
            publish(routes, entry("documents", slow, max_active=settings.slow_slots),
                    entry("operations", fast, "add", max_active=settings.fast_slots))
            tools = ["documents__search", "operations__add"]
            write(auth, {"authorization_generation": "capacity", "principals": [
                {**principal(f"actor-{i}", f"tenant-{i}", token, tools, True), "max_outstanding": settings.actor_limit}
                for i, token in enumerate((ALPHA, BETA))]})
            write(policy, {"rules": []})
            del env["MCPGUARD_DOCUMENTS_ACTIVE"], env["MCPGUARD_OPERATIONS_ACTIVE"]
            env.update(MCPGUARD_ROUTE_CONFIG=str(routes), MCPGUARD_SECURITY="full", MCPGUARD_BASELINES=str(baseline),
                       MCPGUARD_POLICY=str(policy), MCPGUARD_PRINCIPALS_FILE=str(auth))
            if settings.subscriptions:
                env.update(MCPGUARD_SUBSCRIPTIONS="on", MCPGUARD_SUBSCRIPTION_SECONDS="120")
        upstreams = () if settings.full else (slow, fast)
        first = stack.enter_context(ExitStack()) if behavior == "offline-restart" else stack
        port, pid = first.enter_context(gateway_process(str(binary), *upstreams, env=env, include_pid=True))
        if settings.full:
            assert exchange(port, message("tools/list", "enroll"), {"Authorization": "Bearer " + ALPHA})[0] == 200
            for tool in tools:
                approval(str(binary), baseline, tool, pins(baseline, "@registry/" + tool, 0)[1])
            if settings.subscriptions:
                for i, token in enumerate((ALPHA, BETA)):
                    identity = f"subscription-{i}"
                    acknowledged(stack.enter_context(listen(port, identity, token)), identity)
            dispatch.clear()
        def telemetry_drained(endpoint=port, offline=False):
            current = metrics(endpoint)
            if any(current[name] for name in TELEMETRY_PENDING if not (offline and name == PREFIX + "pending")):
                return None
            if wire_limit is not None and current[PREFIX + "inflight_groups"]:
                return None
            if settings.telemetry != "off":
                try:
                    accounting = reconcile(current)
                except ValueError:
                    # Dequeue precedes the SQLite transaction and publication of its counters.
                    return None
                delivered = current["mcpguard_telemetry_export_spans_delivered_total"]
                if behavior:
                    delivered += current["mcpguard_telemetry_failed_batch_spans_total"]
                if wire_limit is not None:
                    delivered += current[PREFIX + "budget_spans_total"]
                    if offline:
                        if not current[PREFIX + "pending"]:
                            return None
                        return current
                if delivered != accounting["buffered"] - accounting["post_buffer_eviction"] + current.get(PREFIX + "opening_spans_total", 0):
                    return None
            return current

        initial = wait(telemetry_drained)
        interval = getattr(settings, "checkpoint_offers", 0)
        journal = stack.enter_context(OfferJournal(output / "requests.jsonl", interval)) if interval else None
        pool = stack.enter_context(ThreadPoolExecutor(settings.clients))
        before = resource_sample(pid)
        start = monotonic_ns()
        if behavior:
            collector.origin_ns = start

        def send(case, planned):
            try:
                row = exchange_case(port, case, planned, settings)
                if journal:
                    journal.record(row)
                return row
            finally:
                slots.release()

        for case in plan:
            if settings.fixed_concurrency:
                slots.acquire()
                planned = monotonic_ns()
            else:
                planned = start + case["planned_ns"]
                delay_ns = planned - monotonic_ns()
                if delay_ns > 0:
                    sleep(delay_ns / 1e9)
                miss = None
                if monotonic_ns() - planned > 2 * 10**9 // settings.rates[case["step"]]:
                    miss = "schedule_miss"
                elif not slots.acquire(blocking=False):
                    miss = "capacity_miss"
                if miss:
                    rows.append({"id": case["id"], "kind": case["kind"], "step": case["step"], "actor": case["actor"],
                                 "sent": False, "client": miss})
                    if journal:
                        journal.record(rows[-1])
                    continue
            pending.append(pool.submit(send, case, planned))
        rows.extend(job.result() for job in pending)
        measured = (monotonic_ns() - start) / 1e9
        def drained():
            snapshot = metrics(port)
            return snapshot if not any(snapshot[key] for key in ("mcpguard_proxy_request_contexts",
                "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests", "mcpguard_upstream_requests")) else None
        final = wait(drained)
        service_window = monotonic_ns() - start
        after = resource_sample(pid)
        if settings.telemetry != "off":
            if behavior == "offline-restart":
                final = wait(lambda: telemetry_drained(offline=True), seconds=36)
                usage = resource_sample(pid)
                first.close()
                with closing(sqlite3.connect((scratch / "spool.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                    ledger = db.execute("SELECT state,count(*),sum(spans),sum(critical_count) FROM batches "
                                        "GROUP BY state ORDER BY state").fetchall()
                write(output / "before-restart.json", ledger)
                pending, = [r for r in ledger if r[0] == 0]
                if any(r[0] == 1 for r in ledger) or pending[1] != final[PREFIX + "pending"]:
                    raise ValueError("Spool changed between observation and shutdown")
                with collector.lock:
                    spent = collector.totals["total_bytes"]
                    if spent != final[PREFIX + "export_body_bytes_total"] or spent > wire_limit or collector.active:
                        raise ValueError("Unsettled export at shutdown")
                    collector.epoch, collector.behavior = 2, "healthy"
                resumed = {**env, "MCPGUARD_OTLP_SPOOL_WIRE_BYTES": str(wire_limit - spent)}
                resumed.pop("MCPGUARD_TRACE_LOG")
                restart = monotonic_ns()
                port2, pid2 = stack.enter_context(gateway_process(str(binary), *upstreams, env=resumed, include_pid=True))
                def replayed():
                    current = telemetry_drained(port2)
                    return current if current and current[PREFIX + "opening_spans_total"] == pending[2] else None
                replay = wait(replayed, seconds=36)
                replay_usage = resource_sample(pid2)
                write(output / "replay-metrics.json", replay)
            else:
                final = wait(telemetry_drained, seconds=36)
                if wire_limit is not None:
                    usage = resource_sample(pid)
            drained_ns = monotonic_ns() - start
            with collector.lock:
                delivered = "mcpguard_telemetry_export_spans_delivered_total"
                assert final[delivered] + (replay[delivered] if replay else 0) == collector.totals["confirmed_spans"]
                if wire_limit is not None:
                    assert collector.totals["total_bytes"] <= wire_limit and collector.peak <= 1 and not collector.active
                    collector.totals["peak_inflight"] = collector.peak
                write(output / "collector.json", {**collector.totals, "digest_chain": collector.wire_hash.hexdigest()})

    rows.sort(key=lambda row: row["id"])
    if [row["id"] for row in rows] != list(range(len(plan))):
        raise ValueError("incomplete offer identity accounting")
    seconds = measured if settings.fixed_concurrency else settings.seconds * len(settings.rates)
    summary = {"policy": mode, "planned": len(plan), "window_seconds": seconds, "wall_seconds": measured,
               "gateway_offered": final["mcpguard_proxy_offered_total"] - initial["mcpguard_proxy_offered_total"],
               "admitted": final["mcpguard_proxy_admitted_total"] - initial["mcpguard_proxy_admitted_total"],
               "upstream_dispatches": dict(Counter(f"{item['server']}:{item['method']}" for item in dispatch)),
               "resources": {"before": before, "after": after}, "all": summarize(rows, seconds),
               "classes": {kind: summarize([row for row in rows if row["kind"] == kind], seconds)
                           for kind in sorted(set(settings.mix))}}
    summary["slots"] = None if reference else {}
    if settings.phase_audit:
        summary["phase_audit"] = attach_phases(rows, output / "timings.jsonl")
    if settings.full:
        summary["actors"] = {actor: summarize([row for row in rows if row["actor"] == actor], seconds) for actor in (0, 1)}
    summary["faults_applied"] = final["mcpguard_fault_injected_total"] - initial["mcpguard_fault_injected_total"]
    if settings.telemetry != "off":
        summary["telemetry_including_setup"] = reconcile(final)
        if behavior:
            write(output / "batches.json", collector.history)
            summary["telemetry_drain_ns"] = drained_ns - service_window
            summary["delivery"] = delivery_counts(collector.history, output / "timings.jsonl", rows, final, bool(reference), replay)
            if wire_limit is not None:
                summary["resources"]["drained"] = usage
                if replay is not None:
                    summary["resources"]["replay"] = replay_usage
                    summary["replay_ns"] = drained_ns - (restart - start)
                    summary["replay_wire_limit"] = wire_limit - spent
    summary["slot_observation_ns"] = service_window
    budgets = (("documents", settings.slow_slots), ("operations", settings.fast_slots))
    for route, limit in (() if reference else budgets):
        key = '{server="' + route + '"}'
        if final["mcpguard_upstream_slots" + key] or final["mcpguard_upstream_slots_peak" + key] > limit:
            raise ValueError(f"bad final or peak slot count on {route}")
        occupied = final["mcpguard_upstream_slot_occupied_ns_total" + key] - initial["mcpguard_upstream_slot_occupied_ns_total" + key]
        acquisitions = final["mcpguard_upstream_slot_acquisitions_total" + key] - initial["mcpguard_upstream_slot_acquisitions_total" + key]
        summary["slots"][route] = {"acquisitions": acquisitions,
                                   "occupied_ns": occupied, "capacity": limit,
                                   "busy_fraction": occupied / (service_window * limit)}
    if not settings.fixed_concurrency:
        summary["steps"] = [summarize([row for row in rows if row["step"] == step], settings.seconds)
                            for step in range(len(settings.rates))]
    if summary["all"]["sent"] != summary["gateway_offered"] and not summary["all"]["client"].get("transport_error"):
        raise ValueError("sent and gateway-offered counters disagree without a transport error")
    if final["mcpguard_proxy_active_peak"] > settings.active or final["mcpguard_proxy_queued_peak"] > settings.queue:
        raise ValueError("measured resource use exceeds the configured hard bound")
    write(output / "requests.json", rows)
    if journal:
        verify_journal(output, len(plan))
        summary["checkpoint"] = {"rows": journal.recorded, "syncs": journal.syncs, "largest_batch": journal.largest_batch}
    write(output / "initial-metrics.json", initial)
    write(output / "dispatch.json", dispatch)
    write(output / "metrics.json", final)
    write(output / "summary.json", summary)
    return summary


def run(settings, output):
    binary = settings.gateway.resolve(strict=True)
    if getattr(settings, "reference_23", None) and digest(binary) != settings.reference_23:
        raise ValueError("Telemetry reference binary does not match its frozen digest")
    if sum(settings.rates) * settings.seconds > MAX_OFFERS:
        raise ValueError("window exceeds the 35,000-offer budget")
    plan = schedule(settings.rates, settings.seconds, settings.mix, settings.burst, settings.seed, settings.tail_ms)
    output.mkdir()
    write(output / "plan.json", plan)
    design = {key: value for key, value in vars(settings).items() if key not in {"output", "gateway"}}
    if design.get("wire_bytes") is None:
        design.pop("wire_bytes", None)
    design.update(plan_sha256=digest(output / "plan.json"), gateway_sha256=digest(binary),
                  source_tree_sha256=tree_hash(), runner_sha256=digest(Path(__file__)))
    if getattr(settings, "collector", None):
        design["collector_sha256"] = digest(Path(__file__).with_name("l3_collector.py"))
    if getattr(settings, "checkpoint_offers", 0):
        design["checkpoint_runner_sha256"] = digest(Path(__file__).resolve().parents[2] / "tools/l1_checkpoints.py")
    else:
        design.pop("checkpoint_offers", None)
    write(output / "design.json", design)
    results = [window(binary, output / mode, plan, settings, mode) for mode in settings.policies]
    write(output / "report.json", results)
    write(output / "manifest.json", {**design, "sha256": {path.relative_to(output).as_posix(): digest(path)
        for path in sorted(output.rglob("*")) if path.is_file()}})
    if not settings.output or settings.require_complete:
        for item in results:
            if settings.phase_audit and item["phase_audit"]["sent_without_terminal"]:
                raise ValueError("Functional window is missing gateway terminal timings")
            expected = sum(case["kind"] != "cancel" for case in plan)
            if (item["all"]["semantic_success"] != expected or
                    item["all"]["client"].get("cancel_after_progress", 0) != len(plan) - expected):
                raise ValueError("functional smoke requires every planned result to be correct")
            if settings.fault_delay_ms and item["faults_applied"] != sum(case["kind"] == "slow" for case in plan):
                raise ValueError("fixture delay count differs from the planned slow calls")
    return results


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--policies", nargs="+", choices=("fifo", "disjoint", "branch", "branch-refresh"), default=["disjoint", "branch"])
    cli.add_argument("--phase-audit", action="store_true", help="join client and gateway timings by per-offer trace ID")
    cli.add_argument("--checkpoint-offers", type=int,
                     metavar="1..35000", help="durably append every N completed offers, including client misses")
    cli.add_argument("--rates", nargs="+", type=int, default=[12])
    cli.add_argument("--mix", nargs="+", choices=("fast", "slow", "catalog", "stream", "cancel"),
                     default=["fast", "slow", "fast", "catalog"])
    cli.add_argument("--full", action="store_true")
    cli.add_argument("--telemetry", choices=("off", "structure", "diagnostic", "boundary"), default="off")
    cli.add_argument("--collector", choices=("healthy", "slow", "intermittent", "outage", "offline-restart"),
                     help="immediate, delayed, every fourth refusal, middle-half outage or loss of replies until restart")
    cli.add_argument("--spool-export", choices=("sync", "async"))
    cli.add_argument("--wire-groups", type=int, choices=range(1, 9))
    cli.add_argument("--wire-policy", choices=("fixed", "critical-single"))
    cli.add_argument("--wire-bytes", type=int, help="hard cap on all metered OTLP bodies, including setup and replay")
    cli.add_argument("--reference-23", metavar="SHA256", help="pinned 2.3 telemetry control without slot and upload counters")
    cli.add_argument("--subscriptions", action="store_true")
    cli.add_argument("--require-complete", action="store_true", help="require all planned successes and cancellations")
    cli.add_argument("--fixed-concurrency", action="store_true")
    cli.add_argument("--seed", type=int, default=741215)
    for name, default, minimum, maximum in (
        ("seconds", 1, 1, 120), ("clients", 12, 1, 64), ("burst", 1, 1, 64),
        ("active", 5, 1, 64), ("queue", 16, 0, 128), ("queue-ms", 350, 1, 5000),
        ("deadline-ms", 650, 1, 10000), ("slow-slots", 1, 1, 64), ("fast-slots", 4, 1, 64),
        ("slow-ms", 80, 0, 500), ("fast-ms", 4, 0, 500), ("tail-ms", 0, 0, 500),
        ("actor-limit", 8, 1, 192), ("consumer-ms", 0, 0, 500), ("producer-ms", 25, 1, 500),
        ("fault-delay-ms", 0, 0, 500)):
        cli.add_argument("--" + name, type=int, default=default, choices=range(minimum, maximum + 1), metavar=f"{minimum}..{maximum}")
    options = cli.parse_args()
    if options.wire_bytes is not None and (not 0 <= options.wire_bytes <= 4294967295 or
            not options.collector or options.reference_23):
        cli.error("--wire-bytes requires a current measured collector and a limit in 0..4294967295")
    if options.collector == "offline-restart" and (not options.wire_bytes or options.subscriptions or options.fixed_concurrency):
        cli.error("offline-restart requires a positive wire cap and scheduled arrivals without subscriptions")
    if options.collector:
        if options.telemetry == "off" or (options.collector == "outage" and options.fixed_concurrency):
            cli.error("collector profiles require telemetry and an outage requires scheduled arrivals")
        options.phase_audit = True
        options.spool_export = options.spool_export or "sync"
        options.wire_groups = options.wire_groups or 1
        options.wire_policy = options.wire_policy or "fixed"
    elif options.spool_export or options.wire_groups or options.wire_policy:
        cli.error("export settings require an explicit --collector profile")
    if options.reference_23 and (not options.collector or options.spool_export != "sync" or
            options.wire_policy != "fixed" or options.telemetry == "boundary" or
            any(mode not in {"fifo", "disjoint"} for mode in options.policies)):
        cli.error("the 2.3 control requires the original scheduler, telemetry profiles and fixed synchronous sender")
    if len(options.policies) != len(set(options.policies)) or not all(1 <= rate <= 288 for rate in options.rates):
        cli.error("use distinct policies and rates in 1..288")
    if sum(options.rates) * options.seconds > MAX_OFFERS:
        cli.error("window exceeds the 35,000-offer budget")
    if options.checkpoint_offers is not None and not 1 <= options.checkpoint_offers <= MAX_OFFERS:
        cli.error("--checkpoint-offers must be in 1..35000")
    if options.subscriptions and (not options.full or options.fixed_concurrency or options.seconds * len(options.rates) > 110):
        cli.error("subscription windows require --full, scheduled arrivals and at most 110 seconds")
    with tempfile.TemporaryDirectory(prefix="l1-capacity-") as tmp:
        summaries = run(options, options.output or Path(tmp) / "results")
        for summary in summaries:
            print(json.dumps({"policy": summary["policy"], "offered": summary["planned"], **summary["all"]}))
