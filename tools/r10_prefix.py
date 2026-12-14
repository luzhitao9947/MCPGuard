"""Count only complete checkpointed cycles after an operator stop. Never issue a formal R9 receipt."""
import argparse
from collections import Counter
from itertools import islice
import json
from pathlib import Path

from tools.r9_common import SETTINGS, JOURNALS, digest, planned, program
from tools.r9_validate import Groups, confirm_peer, confirm_trace, confirm_wire, lines, receipts
from tools.s11_semantic_acceptance import check, decode


def prefix(d):
    def load(name):
        return decode((d / name).read_bytes())
    frozen, setup, cut, stop = map(load, ("frozen.json", "setup.json", "checkpoint.json", "exit.json"))
    check(frozen["program"] == program() and setup["settings"] == SETTINGS and frozen["seconds"] == 14400,
          "input identity")
    check(stop["state"] == "interrupted" and stop["validation"] is None and
          stop["error"] == "Supervisor signal 15" and stop["nonce"] == frozen["nonce"] == cut["nonce"],
          "requires an explicitly stopped trial")
    n = cut["offers"]
    check(0 < n == cut["sent"] < 28800 and n % 60 == 0, "not a complete checkpoint")
    samples = [p for p, _ in lines(d / "timeline.jsonl")]
    check(samples[-1] == cut and [p["offers"] for p in samples] == list(range(0, n + 1, 60)), "timeline")
    for i, p in enumerate(samples):
        check(p["nonce"] == cut["nonce"] and p["gateway"] == setup["gateway"] and p["runner"] == setup["runner"]
              and p["sent"] == p["offers"] and (not i or p["mono_ns"] > samples[i-1]["mono_ns"]), "sample")
    # The start stamp is written only in terminal.json. The initial checkpoint precedes it.
    # Use that lower bound for a conservative upper bound on offer lag.
    anchor = samples[0]["mono_ns"]
    planned_rows = [p for p, _ in islice(lines(d / "plan.jsonl"), n + 1)]
    traces = {p["trace_id"] for p in planned_rows}
    check(len(traces) == n + 1, "incomplete or duplicate plan")
    totals, posts = Counter(), Counter()
    peers = Groups((r["trace_id"], r) for r, _ in lines(d / "upstream.jsonl") if r["trace_id"] in traces)
    audit = Groups((r["trace_id"], r) for r, _ in lines(d / "gateway.jsonl") if r["trace_id"] in traces)
    collector = Groups((t, s) for t, s in receipts(d / "collector.jsonl", posts) if t in traces)
    tail = 0
    for index, (wire, _) in enumerate(lines(d / "responses.jsonl"), -1):
        check(wire["id"] == str(index), "client record order")
        if index >= n:
            tail += 1
            continue
        case = planned_rows[index+1]
        check(case == planned(frozen["nonce"], index), "plan identity")
        confirm_wire(case, wire, anchor)
        trace = case["trace_id"]
        rows = audit.take(trace, lambda g: g and g[-1]["event"] == "mcp.gateway.receive")
        spans = collector.take(trace, lambda g: len(g) == len(rows))
        branches = confirm_trace(case, wire, rows, spans, totals)
        upstream = peers.take(trace, lambda g: len(g) == len(branches))
        confirm_peer(case, wire, upstream, setup["ports"], branches, rows[-1]["attributes"])
        if index >= 0:
            kind = case["kind"]
            totals.update(sent=1, upstream_requests=len(upstream), correct_results=int(kind not in ("deny","cancel")),
                          protected=int(kind == "deny"), matched_eof=int(kind == "cancel"))
    for stream in (audit, collector, peers):
        stream.finish()
    check(totals["sent"] == n and totals["correct_results"] == 4 * n // 6 and
          totals["protected"] == totals["matched_eof"] == n // 6 and totals["upstream_requests"] == n * 10 // 6,
          "workload composition")
    counters = cut["counters"]
    check(totals["spans"] == counters["telemetry_spool_generated_spans_total"] and
          totals["critical"] == counters["telemetry_spool_generated_critical_spans_total"], "producer counts")
    return dict(scope="checkpoint_prefix_only", terminal_verified=False, endurance_verified=False,
                gateway=frozen["gateway"], nonce=frozen["nonce"], planned=28800, checkpoints=len(samples),
                counters=totals, spans_include_enrollment=True, later_client_records_excluded=tail,
                confirmed_by_checkpoint=counters["telemetry_spool_fully_confirmed_spans_total"],
                sha256={name: digest(d / name) for name in (*JOURNALS, "setup.json", "exit.json",
                                                            "checkpoint.json", "frozen.json")})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("capture", type=Path)
    print(json.dumps(prefix(cli.parse_args().capture), indent=2))
