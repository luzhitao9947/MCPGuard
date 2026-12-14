"""Independently join bounded R9 journals and reject incomplete or discontinuous evidence."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from tools.r2_accounting import close
from tools.r9_common import JOURNALS, LIMIT, SETTINGS, digest, planned, program
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, check, check_response, decode, require_result
from tools.spool_accounting import PREFIX


def lines(path):
    limit = 1024**2 if path.name == "collector.jsonl" else 128 * 1024 if path.name == "responses.jsonl" else 8192
    with path.open("rb") as stream:
        while raw := stream.readline(limit + 1):
            check(len(raw) <= limit and raw.endswith(b"\n"), "oversized or truncated " + path.name)
            yield decode(raw), len(raw) - 1


class Groups:
    """At most 256 out-of-order groups, each with at most 64 matched facts."""
    def __init__(self, records):
        self.records = iter(records)
        self.pending = defaultdict(list)

    def take(self, trace, complete):
        group = self.pending[trace]
        while not complete(group):
            record = next(self.records, None)
            check(record is not None, "missing observation " + trace)
            key, value = record
            self.pending[key].append(value)
            check(len(self.pending) <= 256 and len(self.pending[key]) <= 64, "reorder or span limit")
        return self.pending.pop(trace)

    def finish(self):
        check(not self.pending and next(self.records, None) is None, "unmatched evidence")


def receipts(path, counts):
    for post, size in lines(path):
        resource, = post["resourceSpans"]
        scope, = resource["scopeSpans"]
        spans = scope["spans"]
        ids = {span["traceId"] for span in spans}
        check(0 < len(ids) <= 8 and (len(ids) == 1 or all(s["status"]["code"] == 0 for s in spans)),
              "critical group shared a delivery")
        counts.update(posts=1, wire_bytes=size)
        for span in spans:
            yield span["traceId"], (counts["posts"], span["spanId"], span["name"], span["parentSpanId"], span["status"]["code"])


def confirm_wire(plan, wire, start):
    key, kind = plan["id"], plan["kind"]
    check(wire["id"] == key and wire["sent"] is True and "error" not in wire, "missed or failed offer " + key)
    check(wire["start_ns"] <= wire["connected_ns"] <= wire["sent_ns"] <= wire["headers_ns"] <= wire["closed_ns"],
          "inconsistent client timeline")
    if kind != "enroll":
        check(0 <= wire["start_ns"] - start - plan["offset_ns"] <= 250_000_000, "offer timing")
    if kind == "deny":
        reply = decode(wire["body"])
        check(wire["status"] == 403 and wire["media"] == "application/json" and reply["id"] == key and
              reply["jsonrpc"] == "2.0" and "result" not in reply and reply["error"]["data"]["reason"] == "protected",
              "unexpected rejection")
    elif kind == "enroll":
        check(wire["status"] == 200 and require_result(decode(wire["body"]), key)["tools"] == [], "setup result")
    else:
        check_response(kind, key, wire)
        if kind in ("stream", "cancel"):
            frames = [decode(text[6:]) for text in wire["body"].splitlines() if text]
            marked = [frame.get("params", frame.get("result")) for frame in frames]
        else:
            result = decode(wire["body"])["result"]
            marked = result["tools"] if kind == "catalog" else [result]
        check(all(value["_meta"]["io.mcpguard/contentTrust"] == "untrusted" for value in marked), "security marking")


def confirm_trace(plan, wire, rows, delivered, counts):
    kind, actor = plan["kind"], plan["actor"]
    root = rows[-1]
    check(root["parent_span_id"] == plan["parent"] and wire["carrier"] ==
          f"00-{plan['trace_id']}-{root['span_id']}-01" and re.fullmatch("[a-f0-9]{16}", root["span_id"]),
          "client and terminal do not match")
    check(root["attributes"]["http.response.status_code"] == wire["status"] and
          root["failed"] is (kind in ("deny", "cancel")), "gateway outcome")
    check(len({row["span_id"] for row in rows}) == len(rows), "duplicate audit span")
    check(all(r["parent_span_id"] == root["span_id"] for r in rows[:-1]), "orphan child")
    check([r["group_ordinal"] for r in rows] == list(range(1, len(rows) + 1)) and
          len({r["request_group_id"] for r in rows}) == 1, "incomplete request group")
    audit = Counter()
    denies = []
    for row in rows:
        a = row["attributes"]
        check(row["sampled"] is True and a.get("mcp.client.id") == f"actor-{actor}" and
              a.get("mcp.tenant.id") == f"tenant-{actor}" and a.get("mcpguard.authorization.generation") == "r9"
              and a.get("mcpguard.credential.generation") == 2, "wrong authenticated owner")
        audit[(row["span_id"], row["event"], row["parent_span_id"], 2 if row["failed"] else 0)] += 1
        if a.get("mcp.security.decision") == "DENY":
            denies.append(a["mcp.security.reason"])
    expected = {"deny": ["protected"], "enroll": ["definition_quarantined"] * 2}
    check(denies == expected.get(kind, []), "security decision mismatch")
    check(len({item[0] for item in delivered}) == 1 and Counter(item[1:] for item in delivered) == audit,
          "split request group or OTLP and local audit disagree")
    counts.update(spans=len(rows), critical=sum(r["failed"] for r in rows))
    return [r for r in rows if r["event"] == "mcp.upstream.request"]


def confirm_peer(plan, wire, peers, ports, branches, terminal):
    kind = plan["kind"]
    if kind in ("catalog", "enroll"):
        expected = [("documents", "tools/list"), ("operations", "tools/list")]
    elif kind == "deny":
        expected = []
    else:
        server = "documents" if kind == "documents" else "operations"
        expected = [(server, "tools/list"), (server, "tools/call")]
    check(sorted((row["server"], row["method"]) for row in peers) == sorted(expected), "actual dispatch differs")
    observed = {row["parent_span"]: row for row in peers}
    check(len(observed) == len(peers) == len(branches), "ambiguous upstream branch")
    for branch in branches:
        attrs = branch["attributes"]
        peer = observed[branch["span_id"]]
        check(peer["id"] == plan["id"] and peer["server_port"] == ports[peer["server"]] and
              peer["method"] == attrs["mcp.method"] and peer["server"] == attrs["mcp.upstream.name"]
              and wire["connected_ns"] <= peer["entered_ns"] <= peer["finished_ns"], "wrong upstream owner")
        business = peer["method"] == "tools/call"
        cancelled = kind == "cancel" and business
        check(attrs["mcp.transport.result"] == ("cancelled" if cancelled else "ok") and
              branch["failed"] is cancelled and attrs["mcp.transport.submitted"] is True, "transport mismatch")
        if cancelled:
            first, = peer["progress"]
            check(peer["termination"] == "eof" and first <= wire["cancel_ns"] <= wire["closed_ns"] and
                  0 <= peer["termination_ns"] - wire["cancel_ns"] <= 2_000_000_000 and
                  terminal["mcp.response.termination"] == "interrupted" and terminal["mcp.stream.events_released"] == 1,
                  "missing first-frame cancellation or same-peer EOF")
        elif kind == "stream" and business:
            check(len(peer["progress"]) == 4 and terminal["mcp.response.termination"] == "completed" and
                  terminal["mcp.response.commit"] == "final", "invalid stream completion")


def reconcile(setup, terminal, totals, cycles):
    init, end = setup["initial"], terminal["final"]
    for cut in (init, end):
        check(all(cut[key] == 0 for key in ZERO_AT_DRAIN), "retained resources")
        check(not cut[PREFIX + "errors_total"] and not cut[PREFIX + "fallback_spans_total"], "spool unavailable")
    check(setup["fd"] == terminal["fd"] and terminal["fd"]["descriptors"] and
          terminal["fd"]["tcp"] == [[f'0100007F:{setup["ports"]["gateway"]:04X}', "0A"]],
          "descriptor leak, replacement or residual connection")
    check(init["mcpguard_proxy_offered_total"] == init["mcpguard_proxy_finished_total"] == 1, "setup count")
    for name, expected in (("proxy_offered_total", 6), ("proxy_admitted_total", 5), ("proxy_finished_total", 5),
                           ("proxy_cancelled_total", 1), ('security_decisions_total{decision="deny"}', 1),
                           ("upstream_duration_us_count", 10)):
        key = "mcpguard_" + name
        check(end[key] - init[key] == cycles * expected, "lifecycle count " + key)
    for route, slots in (("documents", 1), ("operations", 3)):
        suffix = '{server="' + route + '"}'
        check(end["mcpguard_upstream_slots" + suffix] == 0 and
              1 <= end["mcpguard_upstream_slots_peak" + suffix] <= slots, "slot count")
    check(end["mcpguard_proxy_active_peak"] <= 4 and end["mcpguard_proxy_queued_peak"] <= 8, "peak budget")
    account = close(end)
    check(account["generated"] == account["confirmed"] == totals["spans"] and
          account["critical_generated"] == totals["critical"] and
          account["critical_confirmed_range"] == [totals["critical"]] * 2 and
          not any(account[k] for k in ("unknown", "partial", "recovered_unknown", "legacy_claimed", "budget_dropped")) and
          not end[PREFIX + "opening_spans_total"] and not end[PREFIX + "replayed_spans_total"],
          "telemetry conservation")
    check(end["mcpguard_telemetry_export_attempt_total"] == totals["posts"] and
          end[PREFIX + "export_body_bytes_total"] == totals["wire_bytes"] <= int(SETTINGS["MCPGUARD_OTLP_SPOOL_WIRE_BYTES"]),
          "collector body count")
    return account


def continuity(directory, frozen, setup, terminal):
    seconds, nonce = frozen["seconds"], frozen["nonce"]
    check(seconds in (12, 60, 14400) and terminal["nonce"] == nonce and setup["settings"] == SETTINGS, "run identity")
    check(terminal["gateway_exit"] == 0 and terminal["sent"] == 2 * seconds and
          setup["gateway"]["parent"] == setup["runner"]["pid"] and
          setup["runner"]["parent"] == frozen["supervisor"]["pid"], "process tree or terminal")
    begin, end = terminal["start"], terminal["end"]
    duration = end["mono_ns"] - begin["mono_ns"]
    check(seconds * 10**9 <= duration < (seconds + 3) * 10**9 and
          abs(end["wall_ns"] - begin["wall_ns"] - duration) < 10**10, "discontinuous time axis")
    expected = [*range(0, seconds * 2, 60), seconds * 2]
    previous, last = None, None
    peaks = Counter()
    for (sample, _), offered in zip(lines(directory / "timeline.jsonl"), expected, strict=True):
        check(sample["nonce"] == nonce and sample["offers"] == sample["sent"] == offered, "checkpoint counts")
        check(all(sample[k] == setup[k] == terminal[k] for k in ("gateway", "runner")), "process changed")
        check(sample["counters"]["proxy_offered_total"] == offered + 1, "gateway offers differ from checkpoint")
        check(max(sample["footprint"].values()) <= LIMIT, "disk usage")
        if previous:
            check(0 < sample["mono_ns"] - previous["mono_ns"] < 60 * 10**9, "checkpoint gap")
            check(all(value >= previous["counters"][key] for key, value in sample["counters"].items()
                      if key.endswith("_total")), "counter regression")
            check(all(sample["journal_bytes"][name] >= previous["journal_bytes"][name] for name in JOURNALS),
                  "evidence shrinkage")
        for key, count in sample["resources"].items():
            peaks[key] = max(peaks[key], count)
        previous, last = sample, offered
    check(last == seconds * 2 and previous == decode((directory / "checkpoint.json").read_bytes()),
          "missing terminal checkpoint")
    check(max(terminal["footprint"].values()) <= LIMIT and previous["mono_ns"] >= end["mono_ns"], "unclosed window")
    return peaks


def verify(directory, candidate):
    def load(name):
        check((directory / name).stat().st_size < 1024**2, "oversized metadata")
        return decode((directory / name).read_bytes())

    manifest = load("manifest.json")
    check(set(manifest) == set(JOURNALS) | {"frozen.json", "gateway.log", "terminal.json", "checkpoint.json", "setup.json"},
          "manifest scope")
    check(sum((directory / name).stat().st_size for name in manifest) <= LIMIT, "aggregate size budget")
    for name, signature in manifest.items():
        path = directory / name
        check(not path.is_symlink() and path.stat().st_size <= LIMIT and digest(path) == signature, "changed " + name)
    frozen, setup, terminal = load("frozen.json"), load("setup.json"), load("terminal.json")
    check(frozen["gateway"] == candidate and frozen["program"] == program(), "candidate or verifier differs")
    peak = continuity(directory, frozen, setup, terminal)
    seconds = frozen["seconds"]
    counts, actors = Counter(), [Counter(), Counter()]
    audit = Groups((row["trace_id"], row) for row, _ in lines(directory / "gateway.jsonl"))
    peers = Groups((row["trace_id"], row) for row, _ in lines(directory / "upstream.jsonl"))
    collector = Groups(receipts(directory / "collector.jsonl", counts))
    slow = None
    for index, (case, _), (wire, _) in zip(range(-1, 2 * seconds), lines(directory / "plan.jsonl"),
                                         lines(directory / "responses.jsonl"), strict=True):
        check(case == planned(frozen["nonce"], index), "changed offer plan")
        trace, kind = case["trace_id"], case["kind"]
        confirm_wire(case, wire, terminal["start"]["mono_ns"])
        rows = audit.take(trace, lambda group: group and group[-1]["event"] == "mcp.gateway.receive")
        delivered = collector.take(trace, lambda group: len(group) == len(rows))
        branches = confirm_trace(case, wire, rows, delivered, counts)
        remote = peers.take(trace, lambda group: len(group) == len(branches))
        confirm_peer(case, wire, remote, setup["ports"], branches, rows[-1]["attributes"])
        if index < 0:
            continue
        actors[case["actor"]][kind] += 1
        if kind == "documents":
            slow, = [item for item in remote if item["method"] == "tools/call"]
        elif kind == "catalog":
            fast, = [item for item in remote if item["server"] == "operations"]
            counts["catalog_early"] += slow["entered_ns"] <= fast["entered_ns"] < slow["finished_ns"]
        counts["upstream_requests"] += len(remote)
        counts["correct_results"] += kind not in ("deny", "cancel")
        counts["rejections"] += kind == "deny"
        counts["matched_eof"] += kind == "cancel"
    for stream in (audit, peers, collector):
        stream.finish()
    check(actors[0] == actors[1] and len(actors[0]) == 6 and counts["upstream_requests"] == 10 * seconds // 3,
          "actor mix or actual dispatch")
    check(counts["catalog_early"] > 0, "no observed overlap between the two routes")
    account = reconcile(setup, terminal, counts, seconds // 3)
    return {"scope": "formal" if seconds == 14400 else "probe", "seconds": seconds, "gateway_sha256": candidate,
            "planned": seconds * 2, "sent": terminal["sent"], "actors": actors, "observed": counts,
            "goodput_per_s": counts["correct_results"] / seconds, "including_enrollment": account,
            "peak_resources": peak, "reactor_lag_us": terminal["final"]["mcpguard_reactor_timer_lag_peak_us"],
            "fd": len(terminal["fd"]["descriptors"]), "footprint": terminal["footprint"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("--gateway-sha256", required=True)
    args = cli.parse_args()
    print(json.dumps(verify(args.directory, args.gateway_sha256), indent=2))
