"""One sustained R4 no-ACK extension. Use --verify for offline replay without a gateway."""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import sys

from tools import r4_paired as r4
from tools.r3_paired import observe
from tools.r4_paired import ROOT, PREFIX, digest, read, save
from tools.r4_summary import summarize
from tools.s11_semantic_acceptance import check
from tools.spool_accounting import reconcile

GATEWAY = "0b139d254eb41e606eb381405d78f47c4b37f71801f28375942dcffc7706449d"
TREE = "27dbbd3e2d60eef263548ccb84108761df06af250482e010e0e5bd0cea0ce24e"
PLAN = "710265baa949ff482a48f0f8e08b32f2a8178611b0c63c6ae5b6e338631b6304"
JOB = dict(seed=1084093, profile="offline-restart", seconds=132, rate=4, limit=2 * 1024**2,
           order=["fixed4", "sync", "critical4", "async"])


def design():
    files = ["tools/r10_outage.py", "docs/r10-outage.md", "tools/r3_paired.py", "tools/r4_summary.py",
             "tools/r9_supervise.py", "tools/r9_common.py", "tools/s11_semantic_acceptance.py",
             "tools/v2_soak.py", "tools/v2_stream_experiment.py", "tools/v2_stream_soak.py",
             "servers/telemetry.py", "servers/documents.py", "servers/operations.py", "agents/deterministic.py"]
    files.extend("tests/integration/" + module + ".py" for module in (
        "m1", "m2", "m3", "m4", "u1_capacity", "u2_interop", "u3_config", "u3_registry", "u3_multitool",
        "u3_snapshot", "u3_approval_worker", "u4_secure_stream", "u9_telemetry_backoff", "h2_telemetry_retention",
        "u3_policy_snapshot", "s4_open_loop", "u3_registry_live", "u3_revocation", "p3_mrtr_registry",
        "p7_subscriptions", "s2_principals", "s11_saturation"))
    return dict(gateway=GATEWAY, tree=TREE, plan=PLAN, jobs=[JOB],
                inputs={**r4.inputs(), **{name: digest(ROOT / name) for name in files}})


def command(binary, target, arm):
    args = r4.command(binary, target, JOB, arm)
    # The fixture bounds each step at 120 s. Two consecutive steps share the same clock and process.
    args[args.index("--seconds") + 1] = str(JOB["seconds"] // 2)
    args.insert(args.index("--rates") + 1, str(JOB["rate"]))
    return args


def outage(history):
    offsets = [b["offset_ns"] for b in history if b["offset_ns"] is not None]
    lost = [b["offset_ns"] for b in history if b["offset_ns"] is not None and b["epoch"] == 1]
    check(offsets == sorted(offsets) and lost and lost[0] >= 0 and len(lost) < len(offsets), "epoch timing")
    check(lost[-1] - lost[0] >= 120 * 10**9, "less than 120 s of measured no-ACK coverage")
    gap = max(b - a for a, b in zip(lost, lost[1:]))
    check(gap <= 5 * 10**9, "unobserved outage gap")
    return dict(first_ns=lost[0], last_ns=lost[-1], observed_ns=lost[-1] - lost[0], largest_gap_ns=gap,
                unknown_posts=len(lost), first_recovered_ns=offsets[len(lost)])


def recovery(setup, first, second, pending, unknown_batches, unknown_posts):
    check(unknown_batches == unknown_posts and
          first["confirmed"] == setup["confirmed"] and second["unknown"] == 0 and
          second["confirmed"] + second["budget_dropped"] == pending, "failed vs recovery boundary")


def manifest(directory):
    return {p.relative_to(directory).as_posix(): digest(p) for p in sorted(directory.rglob("*"))
            if p.is_file() and p != directory / "manifest.json"}


def audit(d, arm, history, seen, confirmed):
    traces = {r["trace_id"] for r in read(d / "requests.json") if r["sent"]}
    events, critical = defaultdict(list), set()
    with (d / "timings.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            row = json.loads(line)
            trace, span = row["trace_id"], row["span_id"]
            events[trace].append(row)
            if row["failed"] or row["attributes"].get("mcp.security.decision") == "DENY":
                critical.add((trace, span))
    keys = {(t, e["span_id"]) for t, group in events.items() for e in group}
    check(seen <= keys and len(keys) == sum(map(len, events.values())), "unmatched or duplicate identity")
    for batch in history:
        members = set(map(tuple, batch["members"]))
        if arm == "critical4" and critical & members:
            check(len({t for t, _ in members}) == 1, "coalesced critical group")
        for trace in {t for t, _ in members}:
            records = events[trace]
            check((trace in traces) == (batch["offset_ns"] is not None), "setup vs measured trace")
            check(records[-1]["event"] == "mcp.gateway.receive" and
                  [e["group_ordinal"] for e in records] == list(range(1, len(records) + 1)) and
                  all((trace, e["span_id"]) in members for e in records), "partial export")
    return len({t for t, _ in confirmed if t in traces}), len(confirmed & critical), len((seen - confirmed) & critical)


def verify(path, arm):
    mode, groups, policy = r4.ARMS[arm]
    declared = read(path / "manifest.json")
    check(declared.pop("sha256") == manifest(path) and declared == read(path / "design.json"), "arm inventory")
    expected = dict(gateway_sha256=GATEWAY, source_tree_sha256=TREE, plan_sha256=PLAN, seed=JOB["seed"],
                    runner_sha256=digest(r4.RUNNER), collector_sha256=digest(r4.RUNNER.with_name("l3_collector.py")),
                    checkpoint_runner_sha256=digest(ROOT / "tools/l1_checkpoints.py"), rates=[JOB["rate"]] * 2,
                    seconds=JOB["seconds"] // 2, collector=JOB["profile"], wire_bytes=JOB["limit"], spool_export=mode,
                    wire_groups=groups, wire_policy=policy, mix=r4.MIX, full=True, telemetry="diagnostic", phase_audit=True,
                    clients=32, active=5, queue=16, deadline_ms=650, queue_ms=350, actor_limit=8, policies=["disjoint"],
                    slow_slots=1, fast_slots=4, slow_ms=80, fast_ms=4, tail_ms=0, burst=1, subscriptions=False,
                    producer_ms=11, consumer_ms=9, checkpoint_offers=24, fixed_concurrency=False, fault_delay_ms=0,
                    require_complete=False, reference_23=None)
    check(declared == expected and digest(path / "plan.json") == PLAN, "changed inputs")
    d = path / "disjoint"
    r4.verify_journal(d, JOB["rate"] * JOB["seconds"])
    business = observe(d, read(path / "plan.json"), {**declared, "seconds": JOB["seconds"]})["observed"]["all"]
    initial, final, replay, summary, history, meter = (read(d / (name + ".json")) for name in
        ("initial-metrics", "metrics", "replay-metrics", "summary", "batches", "collector"))
    seen, confirmed, traffic = r4.wire(history, JOB, arm)
    timing = outage(history)
    check(meter["total_bytes"] == traffic["bytes"] and meter["digest_chain"] == traffic["digest"] and
          meter["peak_inflight"] == 1, "receiver meter")
    complete, confirmed_critical, unknown_critical = audit(d, arm, history, seen, confirmed)
    inventory = read(d / "before-restart.json")
    ledger = {state: (n, spans, critical) for state, n, spans, critical in inventory}
    check(len(ledger) == len(inventory), "duplicate SQLite state")
    groups, pending, critical = ledger[0]
    check(1 not in ledger and 0 < groups == final[PREFIX + "pending"] <= 128, "unsettled SQLite inventory")
    check(summary["telemetry_including_setup"] == reconcile(final), "loss distribution")
    setup = r4.close(initial)
    first = r4.close(final, pending=(pending, critical))
    second = r4.close(replay)
    check(setup["generated"] == setup["confirmed"] == traffic["phases"]["setup"]["confirmed"] and
          not second["generated"] and replay[PREFIX + "replayed_groups_total"] == groups, "setup or new generation")
    for stage in ("opening", "replayed"):
        check(tuple(replay[PREFIX + stage + key] for key in ("_spans_total", "_critical_spans_total")) ==
              (pending, critical), "recovery inventory")
    check(summary["replay_wire_limit"] == JOB["limit"] - final[PREFIX + "export_body_bytes_total"] and
          traffic["phases"]["recovery"]["bytes"] == replay[PREFIX + "export_body_bytes_total"], "wire reset")

    def total(key):
        return sum(s[PREFIX + key + "_total"] for s in (final, replay))

    recovery(setup, first, second, pending, final[PREFIX + "unknown_batches_total"], timing["unknown_posts"])
    check(total("export_body_bytes") == traffic["bytes"] and total("attempt_spans") == len(seen) and
          total("unknown_spans") == len(seen - confirmed) and total("fully_confirmed_spans") == len(confirmed) and
          total("fully_confirmed_critical_spans") == confirmed_critical and
          total("unknown_critical_spans") == unknown_critical and not total("partial_batch_spans") and
          not total("errors") and not total("fallback_spans"), "network vs process")
    generated = first["critical_generated"] - setup["critical_generated"]
    delivered = confirmed_critical - setup["critical_generated"]
    check(complete == summary["delivery"]["confirmed_groups"] and 0 <= delivered <= generated and
          delivered == summary["delivery"]["critical_confirmed"], "wire vs audit")
    usage = summary["resources"]
    db_peak = max(s[PREFIX + "database_peak_bytes"] for s in (final, replay))
    check(db_peak <= 2048 * 1024 and summary["slot_observation_ns"] >= 120 * 10**9, "window bounds")
    return dict(plan_sha256=PLAN, planned=business["offered"], sent=business["sent"], business=business,
                goodput=business["goodput_per_s"], p99_us=business["success_p99_us"], traffic=traffic, outage=timing,
                generated=first["generated"] - setup["generated"], critical_generated=generated,
                critical_confirmed=delivered, critical_fraction=delivered / generated if generated else None,
                complete=complete, complete_fraction=complete / business["offered"], critical_unknown=unknown_critical,
                critical_losses=first["critical_losses"], pending_groups=groups, pending_critical=critical,
                pending_spans=pending, replayed=total("replayed_spans"), replay_confirmed=second["confirmed"],
                replay_budget=second["budget_dropped"], unknown=total("unknown_spans"), budget=total("budget_spans"),
                critical_budget=total("budget_critical_spans"), setup_critical=setup["critical_generated"],
                losses=summary["telemetry_including_setup"]["loss_spans_by_reason"], database_peak=db_peak,
                disk_peak=max(s[PREFIX + "disk_peak_bytes"] for s in (final, replay)),
                lag_us=max(s["mcpguard_reactor_timer_lag_peak_us"] for s in (final, replay)),
                peak_rss_kib=max(s["peak_rss_kib"] for s in usage.values()),
                cpu_ticks=usage["drained"]["cpu_ticks"] - usage["before"]["cpu_ticks"] + usage["replay"]["cpu_ticks"],
                drain_ns=summary["telemetry_drain_ns"], replay_ns=summary["replay_ns"])


def run(output, gateway=None, lock=None):
    protocol = design()
    folder = output / str(JOB["seed"])
    if gateway:
        from tools.r9_supervise import bounded
        check(digest(gateway) == GATEWAY and not sys.flags.optimize, "wrong binary or disabled assertions")
        output.mkdir(mode=0o700)
        folder.mkdir()
        save(output / "design.json", protocol)
    else:
        check(read(output / "manifest.json") == manifest(output), "archive inventory")
        check(read(output / "design.json") == protocol, "changed protocol")
    arms = {}
    for arm in JOB["order"]:
        if gateway:
            args = command(gateway, folder / arm, arm)
            save(folder / (arm + "-command.json"), args)
            print("starting", arm, flush=True)
            status = bounded(args, folder, arm, JOB["seconds"] + 180, lock)
            save(folder / (arm + "-exit.json"), status)
            check(status == 0 and digest(gateway) == GATEWAY and protocol == design(), "runner or freeze")
        check(read(folder / (arm + "-exit.json")) == 0, "arm exit")
        arms[arm] = verify(folder / arm, arm)
        print(arm, "verified", flush=True)
    paired = dict(job=JOB, arms=arms, delta=r4.compare(arms))
    if gateway:
        save(folder / "paired.json", paired)
        save(output / "summary.json", summarize(output))
        save(output / "manifest.json", manifest(output))
    else:
        check(read(folder / "paired.json") == paired and read(output / "summary.json") == summarize(output),
              "changed analysis")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--gateway", type=Path)
    mode.add_argument("--verify", action="store_true")
    options = parser.parse_args()
    if options.verify:
        run(options.output.resolve(strict=True))
    else:
        import fcntl
        os.umask(0o077)
        home = Path.home() / ".cache/mcpguard"
        home.mkdir(parents=True, exist_ok=True)
        with (home / "r9-mixed.lock").open("a+b") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(options.output.resolve(), options.gateway.resolve(strict=True), guard.fileno())
