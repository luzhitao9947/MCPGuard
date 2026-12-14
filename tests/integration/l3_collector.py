"""Controlled local OTLP service and independently countable span identities for L1 windows."""
from collections import Counter
from hashlib import sha256
import json
import socket
from time import monotonic_ns, sleep

from s11_saturation import Receiver
from tools.spool_accounting import PREFIX


class MeasuredReceiver(Receiver):
    def do_POST(self):
        service = self.server
        data = self.rfile.read(int(self.headers["Content-Length"]))
        began = monotonic_ns()
        spans = json.loads(data)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        with service.lock:
            offset = began - service.origin_ns if service.origin_ns else None
            fault = service.behavior if offset is not None else "healthy"
            if offset is not None:
                service.attempts += 1
            accepted = not ((fault == "intermittent" and service.attempts % 4 == 0) or
                            fault == "offline-restart" or
                            (fault == "outage" and service.duration_ns // 4 <= offset < 3 * service.duration_ns // 4))
            service.totals["confirmed_spans" if accepted else "refused_spans"] += len(spans)
            service.totals["confirmed_batches" if accepted else "refused_batches"] += 1
            service.totals["total_bytes"] += len(data)
            body = sha256(data)
            service.wire_hash.update(body.digest())
            row = {"offset_ns": offset, "accepted": accepted, "bytes": len(data), "sha256": body.hexdigest(),
                   "members": [(s["traceId"], s["spanId"]) for s in spans]}
            if getattr(service, "byte_limit", None) is not None:
                service.active += 1
                service.peak = max(service.peak, service.active)
                row.update(epoch=service.epoch, http=None if fault == "offline-restart" else 200 if accepted else 503,
                           content_length=int(self.headers["Content-Length"]))
            service.history.append(row)
        if fault == "slow":
            sleep(.08)
        row["response_delay_ns"] = monotonic_ns() - began
        if "epoch" in row:
            with service.lock:
                service.active -= 1
        if fault == "offline-restart":
            # The byte meter has received the body, but the downstream never acknowledges it.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.send_response(200 if accepted else 503)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def delivery_counts(history, audit, offers, final, reference=False, replay=None):
    def total(name):
        return final[name] + (replay[name] if replay is not None else 0)

    remote = set()
    confirmed = set()
    for batch in history:
        for trace, span in batch["members"]:
            key = (trace, span)
            if key in remote:
                raise ValueError("Span was sent more than once")
            remote.add(key)
            if batch["accepted"]:
                confirmed.add(key)
    refused = sum(not batch["accepted"] for batch in history)
    wire_bytes = sum(batch["bytes"] for batch in history)
    if (total("mcpguard_telemetry_export_attempt_total") != len(history) or
            total(PREFIX + "unknown_batches_total") != refused or
            total("mcpguard_telemetry_export_spans_delivered_total") != len(confirmed) or
            total("mcpguard_telemetry_failed_batch_spans_total") != len(remote - confirmed) or
            (not reference and total(PREFIX + "export_body_bytes_total") != wire_bytes)):
        raise ValueError("Collector and gateway disagree on delivery")
    local = set()
    roots = set()
    critical = set()
    measured = {r["trace_id"] for r in offers if r["sent"]}
    with audit.open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            key = row["trace_id"], row["span_id"]
            if key in local:
                raise ValueError("Duplicate local observation")
            local.add(key)
            if key[0] not in measured:
                continue
            attrs = row["attributes"]
            if row["event"] == "mcp.gateway.receive":
                roots.add(key[0])
            if row["failed"] or attrs.get("fault.injected") or attrs.get("mcp.security.decision") == "DENY":
                critical.add(key)
    if not remote <= local:
        raise ValueError("Collector has no corresponding local observations")
    # Loss before worker admission can hide critical spans. Keep that denominator separate.
    delivered = Counter(trace for trace, _ in confirmed if trace in measured)
    observed = Counter(trace for trace, _ in local if trace in measured)
    return {"wire_spans_including_setup": len(remote), "refused_batches": refused, "sent": len(measured),
            "wire_bytes_including_setup": wire_bytes, "gateway_upload_counter_checked": not reference,
            "audit_terminals": len(roots), "confirmed_groups": sum(delivered[t] == observed[t] for t in roots),
            "critical_observed": len(critical), "critical_confirmed": len(critical & confirmed),
            "critical_unobservable_possible": total(PREFIX + "generated_spans_total") != len(local),
            "confirmed_spans": sum(delivered.values()), "observed_spans": sum(observed.values())}
