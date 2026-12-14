"""Meter matched R4 windows or verify their archived receipts without a gateway."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median, quantiles
import subprocess
import sys

from tools.l1_checkpoints import verify_journal
from tools.r2_accounting import close
from tools.spool_accounting import PREFIX


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests/integration/l1_capacity.py"
ARMS = {"sync": ("sync", 1, "fixed"), "async": ("async", 1, "fixed"),
        "fixed4": ("async", 4, "fixed"), "critical4": ("async", 4, "critical-single")}
CONTRASTS = (("critical4", "fixed4"), ("async", "sync"), ("fixed4", "async"))
MIX = ["fast", "catalog", "slow", "stream", "cancel"]


def require(value, reason):
    if not value:
        raise ValueError("R4: " + reason)


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def design(smoke):
    jobs = []
    profiles = ("healthy", "offline-restart") if smoke else ("slow", "healthy", "intermittent", "offline-restart")
    for profile in profiles:
        offline = profile == "offline-restart"
        for _ in range(1 if smoke else 3):
            i = len(jobs)
            order = list(ARMS)
            pos = i % len(order)
            jobs.append({"seed": (847211 if smoke else 841310) + i, "profile": profile,
                         "rate": 12 if smoke else 24 if offline else 36,
                         "seconds": (2 if offline else 1) if smoke else (8 if offline else 4),
                         "limit": (98304 if offline else 16384) if smoke else 262144,
                         "order": order[pos:] + order[:pos]})
    return jobs


def inputs():
    files = [Path(__file__), RUNNER, RUNNER.with_name("l3_collector.py"), ROOT / "docs/r4-budget.md",
             *(ROOT / "tools" / (name + ".py") for name in ("l1_checkpoints", "r2_accounting", "spool_accounting"))]
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in files}


def command(binary, target, job, arm):
    mode, groups, policy = ARMS[arm]
    return [sys.executable, "-B", str(RUNNER), str(binary), "--output", str(target), "--full",
            "--rates", str(job["rate"]), "--seconds", str(job["seconds"]), "--mix", *MIX,
            "--clients", "32", "--policies", "disjoint", "--telemetry", "diagnostic",
            "--collector", job["profile"], "--wire-groups", str(groups), "--wire-policy", policy,
            "--wire-bytes", str(job["limit"]), "--spool-export", mode, "--producer-ms", "11",
            "--consumer-ms", "9", "--checkpoint-offers", "24", "--seed", str(job["seed"])]


def wire(history, job, arm):
    """Rebuild process and time-bucket charges directly from receiver records."""
    chain, seen, confirmed = sha256(), set(), set()
    stages = defaultdict(Counter)
    seconds = defaultdict(Counter)
    attempt = charged = 0
    for batch in history:
        offset, epoch = batch["offset_ns"], batch["epoch"]
        if offset is None:
            require(not attempt and epoch == 1, "late setup")
            phase, expected = "setup", 200
        elif epoch == 2:
            require(job["profile"] == "offline-restart", "unplanned restart")
            phase, expected = "recovery", 200
        else:
            require(epoch == 1 and "recovery" not in stages, "epoch inversion")
            attempt += 1
            phase = "load" if offset < job["seconds"] * 10**9 else "drain"
            expected = None if job["profile"] == "offline-restart" else (
                503 if job["profile"] == "intermittent" and attempt % 4 == 0 else 200)
            if job["profile"] == "slow":
                require(batch["response_delay_ns"] >= 80_000_000, "short slow reply")
        require(batch["http"] == expected and batch["accepted"] is (expected == 200), "receiver behavior")
        size = batch["bytes"]
        require(type(size) is int and size > 0 and size == batch["content_length"], "truncated body")
        charged += size
        require(charged <= job["limit"], "wire limit exceeded")
        chain.update(bytes.fromhex(batch["sha256"]))
        group = [tuple(m) for m in batch["members"]]
        require(group and len({t for t, _ in group}) <= ARMS[arm][1], "group bound")
        require(len(group) == len(set(group)) and not seen.intersection(group), "duplicate export")
        seen.update(group)
        if batch["accepted"]:
            confirmed.update(group)
        tally = {"attempts": 1, "bytes": size, "confirmed" if batch["accepted"] else "unknown": len(group)}
        stages[phase].update(tally)
        seconds["setup" if offset is None else str(offset // 10**9)].update(tally)
    return seen, confirmed, {"bytes": charged, "digest": chain.hexdigest(), "phases": dict(stages),
                             "seconds": dict(seconds)}


def verify(path, binary_sha, job, arm):
    manifest = read(path / "manifest.json")
    for name, expected in manifest["sha256"].items():
        item = path / name
        require(item.resolve().is_relative_to(path.resolve()) and digest(item) == expected, name)
    mode, groups, policy = ARMS[arm]
    for key, value in {"gateway_sha256": binary_sha, "runner_sha256": digest(RUNNER),
                       "collector_sha256": digest(RUNNER.with_name("l3_collector.py")),
                       "checkpoint_runner_sha256": digest(ROOT / "tools/l1_checkpoints.py"),
                       "seed": job["seed"], "collector": job["profile"], "wire_bytes": job["limit"],
                       "spool_export": mode, "wire_groups": groups, "wire_policy": policy,
                       "rates": [job["rate"]], "seconds": job["seconds"], "policies": ["disjoint"],
                       "full": True, "telemetry": "diagnostic", "mix": MIX, "clients": 32,
                       "active": 5, "queue": 16, "slow_slots": 1, "fast_slots": 4, "checkpoint_offers": 24,
                       "producer_ms": 11, "consumer_ms": 9, "fault_delay_ms": 0}.items():
        require(manifest[key] == value, "wrong setting " + key)
    d = path / "disjoint"
    count = job["seconds"] * job["rate"]
    plan = read(path / "plan.json")
    require(len(plan) == count and digest(path / "plan.json") == manifest["plan_sha256"], "plan")
    verify_journal(d, count)
    rows, summary = read(d / "requests.json"), read(d / "summary.json")
    for case, row in zip(plan, rows, strict=True):
        require(all(case[k] == row[k] for k in ("id", "actor", "kind", "step")), "offer identity")
        require(row["client"] != "invalid_response", "invalid response")
    initial, final = read(d / "initial-metrics.json"), read(d / "metrics.json")
    require(not any(final[k] for k in ("mcpguard_proxy_request_contexts", "mcpguard_upstream_requests",
            "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests")), "active request")
    history = read(d / "batches.json")
    seen, confirmed, traffic = wire(history, job, arm)
    meter = read(d / "collector.json")
    require(meter["total_bytes"] == traffic["bytes"] and meter["digest_chain"] == traffic["digest"] and
            meter["peak_inflight"] == 1, "collector")
    setup = close(initial)
    require(setup["confirmed"] == setup["generated"] == traffic["phases"]["setup"]["confirmed"], "setup delivery")
    processes = [final]
    if job["profile"] == "offline-restart":
        ledger = {state: (n, spans, critical) for state, n, spans, critical in read(d / "before-restart.json")}
        require(1 not in ledger and ledger[0][0] == final[PREFIX + "pending"], "shutdown")
        replay = read(d / "replay-metrics.json")
        processes.append(replay)
        accounts = [close(final, pending=ledger[0][1:]), close(replay)]
        require(replay[PREFIX + "generated_spans_total"] == 0 and
                replay[PREFIX + "replayed_groups_total"] == ledger[0][0], "replay work")
        for stage in ("opening", "replayed"):
            require(tuple(replay[PREFIX + stage + k] for k in ("_spans_total", "_critical_spans_total")) ==
                    ledger[0][1:], "replay membership")
        require(summary["replay_wire_limit"] == job["limit"] - final[PREFIX + "export_body_bytes_total"] and
                traffic["phases"]["recovery"]["bytes"] == replay[PREFIX + "export_body_bytes_total"], "reset cap")
    else:
        accounts = [close(final)]

    def total(name):
        return sum(s[PREFIX + name + "_total"] for s in processes)

    require(total("export_body_bytes") == traffic["bytes"] and total("attempt_spans") == len(seen)
            and total("unknown_spans") == len(seen - confirmed) and total("fully_confirmed_spans") == len(confirmed)
            and not total("errors") and not total("partial_batch_spans"), "delivery counters")
    measured = {row["trace_id"] for row in rows if row["sent"]}
    events, critical = defaultdict(list), set()
    with (d / "timings.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            key = item["trace_id"], item["span_id"]
            if item["failed"] or item["attributes"].get("mcp.security.decision") == "DENY":
                critical.add(key)
            events[key[0]].append(item)
    known = {(t, e["span_id"]) for t, group in events.items() for e in group}
    require(len(known) == sum(map(len, events.values())) and seen <= known, "unobserved or duplicate spans")
    require(total("attempt_critical_spans") == len(seen & critical) and
            total("fully_confirmed_critical_spans") == len(confirmed & critical), "critical identities")
    if arm == "critical4":
        for batch in history:
            if critical.intersection(map(tuple, batch["members"])):
                require(len({t for t, _ in batch["members"]}) == 1, "critical group coalesced")
    generated = accounts[0]["critical_generated"] - setup["critical_generated"]
    delivered = len({pair for pair in critical & confirmed if pair[0] in measured})
    require(delivered == total("fully_confirmed_critical_spans") - setup["critical_generated"]
            and 0 <= delivered <= generated, "critical denominator")
    complete = 0
    for t in measured:
        spans = events[t]
        if spans and spans[-1]["event"] == "mcp.gateway.receive" and all((t, s["span_id"]) in confirmed for s in spans):
            require([s["group_ordinal"] for s in spans] == list(range(1, len(spans) + 1)), "partial group")
            complete += 1
    require(complete == summary["delivery"]["confirmed_groups"] and
            delivered == summary["delivery"]["critical_confirmed"], "collector vs local audit")
    client = Counter(row["client"] for row in rows)
    durations = [row["offer_to_result_us"] for row in rows if row.get("semantic_success")]
    require(len(durations) == summary["all"]["semantic_success"] and len(durations) >= 2, "semantic count")
    usage = summary["resources"]
    peak = max(s[PREFIX + "database_peak_bytes"] for s in processes)
    require(peak <= 2048 * 1024, "main database limit")
    return {"plan_sha256": manifest["plan_sha256"], "planned": count, "sent": len(measured),
            "setup_generated": setup["generated"], "setup_critical": setup["critical_generated"],
            "generated": accounts[0]["generated"] - setup["generated"], "critical_generated": generated,
            "accepted": total("producer_accepted_spans") - setup["generated"],
            "buffered": total("buffered_spans") - setup["generated"],
            "attempted": len(seen) - setup["generated"], "confirmed": len(confirmed) - setup["generated"],
            "critical_accepted": total("accepted_critical_spans") - setup["critical_generated"],
            "critical_buffered": total("buffered_critical_spans") - setup["critical_generated"],
            "critical_unknown": total("unknown_critical_spans"),
            "critical_losses": accounts[0]["critical_losses"],
            "critical_confirmed": delivered, "critical_fraction": delivered / generated if generated else None,
            "budget": total("budget_spans"), "budget_critical": total("budget_critical_spans"),
            "unknown": total("unknown_spans"), "replayed": total("replayed_spans"),
            "complete": complete, "complete_fraction": complete / count, "traffic": traffic,
            "omissions": (client["schedule_miss"] + client["capacity_miss"]) / count, "client": client,
            "goodput": len(durations) / job["seconds"], "p99_us": quantiles(durations, n=100, method="inclusive")[98],
            "disk_peak": max(s[PREFIX + "disk_peak_bytes"] for s in processes), "database_peak": peak,
            "lag_us": max(s["mcpguard_reactor_timer_lag_peak_us"] for s in processes),
            "cpu_ticks": usage["drained"]["cpu_ticks"] - usage["before"]["cpu_ticks"] +
                         usage.get("replay", {}).get("cpu_ticks", 0),
            "peak_rss_kib": max(s["peak_rss_kib"] for s in usage.values()),
            "drain_ns": summary["telemetry_drain_ns"], "replay_ns": summary.get("replay_ns")}


def compare(arms):
    require(set(arms) == set(ARMS) and len({a["plan_sha256"] for a in arms.values()}) == 1, "plan mismatch")
    result = {}
    for candidate, control in CONTRASTS:
        x, y = arms[candidate], arms[control]
        result[candidate] = {"control": control, "groups": x["complete_fraction"] - y["complete_fraction"],
                             "critical": x["critical_fraction"] - y["critical_fraction"]
                             if None not in (x["critical_fraction"], y["critical_fraction"]) else None,
                             "goodput": x["goodput"] / y["goodput"] - 1,
                             "p99": x["p99_us"] / y["p99_us"] - 1,
                             "wire_bytes": x["traffic"]["bytes"] - y["traffic"]["bytes"]}
    return result


def conclude(windows):
    result = {}
    for profile in ("slow", "healthy", "intermittent", "offline-restart"):
        group = [w for w in windows if w["job"]["profile"] == profile]
        require(len(group) == 3, "missing paired window")
        result[profile] = {}
        for arm, control in CONTRASTS:
            stats = {"control": control}
            for name in ("groups", "critical", "goodput", "p99", "wire_bytes"):
                changes = [w["delta"][arm][name] for w in group]
                stats[name] = {"paired": changes, "median": median(changes) if None not in changes else None}
            result[profile][arm] = stats
    primary = result["slow"]["critical4"]
    available = all(a["critical_fraction"] is not None and a["omissions"] <= .02
                    for w in windows if w["job"]["profile"] == "slow" for a in w["arms"].values())
    result["criterion_met"] = (primary["critical"]["median"] >= .03 and primary["groups"]["median"] >= -.02
                               and primary["goodput"]["median"] >= -.02 and primary["p99"]["median"] <= .10
                               if available else None)
    return result


def run(output, binary=None, smoke=False):
    if binary:
        output.mkdir()
        protocol = {"gateway": digest(binary), "inputs": inputs(), "smoke": smoke, "jobs": design(smoke)}
        save(output / "design.json", protocol)
    else:
        for name, expected in read(output / "manifest.json").items():
            require((output / name).resolve().is_relative_to(output.resolve()) and digest(output / name) == expected, name)
        protocol = read(output / "design.json")
        smoke = protocol["smoke"]
        require(inputs() == protocol["inputs"] and design(smoke) == protocol["jobs"], "changed study inputs")
    windows = []
    for job in protocol["jobs"]:
        directory = output / str(job["seed"])
        if binary:
            directory.mkdir()
        arms = {}
        for arm in job["order"]:
            target = directory / arm
            if binary:
                args = command(binary, target, job, arm)
                save(directory / (arm + "-command.json"), args)
                with (directory / (arm + ".log")).open("xb") as log:
                    subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=110)
            arms[arm] = verify(target, protocol["gateway"], job, arm)
            print(job["profile"], job["seed"], arm, "verified", flush=True)
        window = {"job": job, "arms": arms, "delta": compare(arms)}
        windows.append(window)
        if binary:
            save(directory / "paired.json", window)
        else:
            require(read(directory / "paired.json") == json.loads(json.dumps(window)), "paired evidence changed")
    if not smoke:
        result = conclude(windows)
        if binary:
            save(output / "primary.json", result)
        else:
            require(result == read(output / "primary.json"), "primary result mismatch")
        print(json.dumps(result))
    if binary:
        require(inputs() == protocol["inputs"] and digest(binary) == protocol["gateway"], "inputs changed")
        save(output / "manifest.json", {p.relative_to(output).as_posix(): digest(p)
                                        for p in output.rglob("*") if p.is_file()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path, nargs="?")
    parser.add_argument("output", type=Path)
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--smoke", action="store_true")
    flags.add_argument("--verify", action="store_true")
    options = parser.parse_args()
    if bool(options.gateway) == options.verify:
        parser.error("provide a gateway for measurement, or only an output with --verify")
    run(options.output.resolve(), options.gateway.resolve(strict=True) if options.gateway else None, options.smoke)
