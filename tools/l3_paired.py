"""Run the preregistered L3 equal-budget windows on two frozen local executables."""
import argparse
from collections import Counter
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
from random import Random
from statistics import median, quantiles
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.l1_checkpoints import verify_journal
from tools.spool_accounting import PREFIX, reconcile

RUNNER = ROOT / "tests/integration/l1_capacity.py"
ARMS = ("reference", "sync", "async")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def save(path, obj):
    with path.open("x", encoding="utf-8") as out:
        json.dump(obj, out, indent=2, allow_nan=False)
        out.write("\n")


def windows(smoke):
    if smoke:
        yield "outage", 632911, ARMS
        return
    index = 633710
    for profile in ("slow", "healthy", "intermittent", "outage"):
        orders = permutations(ARMS) if profile == "slow" else [ARMS, ARMS[::-1]]
        for order in orders:
            yield profile, index, order
            index += 1


def verify(directory, binary_hash, profile, seed, count, arm):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    for name, expected in manifest["sha256"].items():
        path = directory / name
        if not path.resolve().is_relative_to(directory.resolve()) or digest(path) != expected:
            raise ValueError(f"Invalid evidence: {name}")
    if (manifest["gateway_sha256"] != binary_hash or manifest["runner_sha256"] != digest(RUNNER) or
            manifest["collector_sha256"] != digest(RUNNER.with_name("l3_collector.py")) or
            manifest["checkpoint_runner_sha256"] != digest(ROOT / "tools/l1_checkpoints.py") or
            manifest["seed"] != seed or manifest["collector"] != profile or
            manifest["spool_export"] != ("async" if arm == "async" else "sync") or
            manifest["reference_23"] != (binary_hash if arm == "reference" else None)):
        raise ValueError("Unexpected input identity, profile or seed")

    def take(name):
        if name not in manifest["sha256"]:
            raise ValueError(f"Missing hash: {name}")
        return json.loads((directory / name).read_bytes())

    plan = take("plan.json")
    if len(plan) != count or digest(directory / "plan.json") != manifest["plan_sha256"]:
        raise ValueError("Offer count or plan digest mismatch")
    verify_journal(directory / "disjoint", count)
    rows = take("disjoint/requests.json")
    for case, request in zip(plan, rows, strict=True):
        if any(case[key] != request[key] for key in ("id", "kind", "step", "actor")) or request["client"] == "invalid_response":
            raise ValueError("Unmatched plan or invalid protocol response")
    metrics = take("disjoint/metrics.json")
    if any(metrics[name] for name in ("mcpguard_proxy_request_contexts", "mcpguard_upstream_requests",
            "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests", PREFIX + "pending", PREFIX + "errors_total")):
        raise ValueError("Unfinished workload or unavailable storage")
    account = reconcile(metrics)
    summary = take("disjoint/summary.json")
    batches = take("disjoint/batches.json")
    if sum(not row["accepted"] for row in batches) != metrics[PREFIX + "unknown_batches_total"]:
        raise ValueError("Incorrect unknown group count")
    confirmed, all_wire = set(), set()
    for batch in batches:
        for trace, span in batch["members"]:
            pair = trace, span
            if pair in all_wire:
                raise ValueError("Duplicate export identity")
            all_wire.add(pair)
            if batch["accepted"]:
                confirmed.add(pair)
    if (metrics["mcpguard_telemetry_export_spans_delivered_total"] != len(confirmed) or
            len(all_wire) + account["post_buffer_eviction"] != account["buffered"]):
        raise ValueError("Wire counters disagree with persistence")
    groups = critical = retained = 0
    for request in rows:
        events = request.get("phases", [])
        complete = bool(events) and any(e["event"] == "mcp.gateway.receive" for e in events)
        for event in events:
            kept = (request["trace_id"], event["span_id"]) in confirmed
            complete &= kept
            # This workload injects no gateway faults. Security denials are marked failed.
            if event["failed"]:
                critical += 1
                retained += int(kept)
        groups += int(complete)
    observed = summary["delivery"]
    if (groups, critical, retained) != tuple(observed[k] for k in ("confirmed_groups", "critical_observed", "critical_confirmed")):
        raise ValueError("Independent request membership check failed")
    client = Counter(r["client"] for r in rows)
    correct = [r["offer_to_result_us"] for r in rows if r.get("semantic_success")]
    if len(correct) != summary["all"]["semantic_success"] or len(correct) < 2:
        raise ValueError("Insufficient verified results")
    stats = summary["resources"]
    return {"plan_sha256": manifest["plan_sha256"], "complete_fraction": groups / count,
            "critical_fraction": retained / critical if critical else None,
            "critical_denominator_incomplete": observed["critical_unobservable_possible"],
            "omissions": (client["schedule_miss"] + client["capacity_miss"]) / count,
            "client": client, "http": summary["all"]["http"], "goodput": len(correct) / summary["window_seconds"],
            "p99_us": quantiles(correct, n=100, method="inclusive")[98],
            "wire_bytes": sum(b["bytes"] for b in batches), "unknown": metrics[PREFIX + "unknown_batches_total"],
            "disk_peak": metrics[PREFIX + "disk_peak_bytes"], "reactor_lag_us": metrics["mcpguard_reactor_timer_lag_peak_us"],
            "cpu_ticks": stats["after"]["cpu_ticks"] - stats["before"]["cpu_ticks"],
            "peak_rss_kib": stats["after"]["peak_rss_kib"], "drain_ns": summary["telemetry_drain_ns"],
            "generated": account["generated"], "buffered": account["buffered"], "confirmed": len(confirmed)}


def compare(arms):
    if len({row["plan_sha256"] for row in arms.values()}) != 1 or set(arms) != set(ARMS):
        raise ValueError("Unmatched arms")
    old, new = arms["sync"], arms["async"]
    available = all(r["critical_fraction"] is not None and not r["critical_denominator_incomplete"]
                    and r["omissions"] <= .02 for r in arms.values())
    return {"groups": new["complete_fraction"] - old["complete_fraction"],
            "critical": new["critical_fraction"] - old["critical_fraction"] if available else None,
            "goodput": new["goodput"] / old["goodput"] - 1, "p99": new["p99_us"] / old["p99_us"] - 1}


def conclude(primary):
    if len(primary) != 6:
        raise ValueError("Need the six prespecified pairs")
    available = all(d["critical"] is not None for d in primary)
    changes = {k: median(d[k] for d in primary) for k in ("groups", "goodput", "p99")}
    changes["critical"] = median(d["critical"] for d in primary) if available else None
    rng = Random(633710)
    groups = [d["groups"] for d in primary]
    cuts = quantiles([median(rng.choices(groups, k=6)) for _ in range(2000)], n=40, method="inclusive")
    met = (changes["groups"] >= .03 and changes["goodput"] >= -.02 and
           changes["p99"] <= .10 and changes["critical"] >= -.02) if available else None
    return {"criterion_met": met, "median_changes": changes, "group_bootstrap_95": [cuts[0], cuts[-1]]}


def run(reference, candidate, output, smoke):
    output.mkdir()
    schedule = list(windows(smoke))
    binaries = {"reference": reference, "sync": candidate, "async": candidate}
    hashes = {key: digest(path) for key, path in binaries.items()}
    if hashes["reference"] == hashes["sync"]:
        raise ValueError("Need separate reference and research binaries")
    save(output / "design.json", {"smoke": smoke, "schedule": schedule, "binaries": hashes,
         "driver_sha256": digest(Path(__file__)), "protocol_sha256": digest(ROOT / "docs/l3-equal-budget.md")})
    primary = []
    for i, (profile, seed, order) in enumerate(schedule):
        window = output / str(i)
        window.mkdir()
        arms = {}
        for arm in order:
            target = window / arm
            mode = "async" if arm == "async" else "sync"
            extra = ["--reference-23", hashes[arm]] if arm == "reference" else []
            args = [sys.executable, "-B", str(RUNNER), str(binaries[arm]), "--output", str(target),
                    "--full", "--rates", "10" if smoke else "48", "--seconds", "1" if smoke else "8",
                    "--mix", "fast", "catalog", "slow", "stream", "cancel", "--clients", "32",
                    "--policies", "disjoint", "--telemetry", "diagnostic", "--collector", profile,
                    "--wire-groups", "1", "--wire-policy", "fixed", "--spool-export", mode,
                    "--producer-ms", "11", "--consumer-ms", "9", "--checkpoint-offers", "48", "--seed", str(seed), *extra]
            save(window / (arm + "-command.json"), args)
            with (window / (arm + ".log")).open("xb") as log:
                subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=110)
            arms[arm] = verify(target, hashes[arm], profile, seed, 10 if smoke else 384, arm)
        delta = compare(arms)
        save(window / "paired.json", {"arms": arms, "delta": delta})
        print(profile, seed, delta, flush=True)
        if profile == "slow":
            primary.append(delta)
    if not smoke:
        save(output / "primary.json", conclude(primary))
    save(output / "manifest.json", {"smoke": smoke, "sha256": {
        p.relative_to(output).as_posix(): digest(p) for p in output.rglob("*") if p.is_file()}})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("reference", type=Path)
    cli.add_argument("candidate", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--smoke", action="store_true")
    args = cli.parse_args()
    run(args.reference.resolve(strict=True), args.candidate.resolve(strict=True), args.output.resolve(), args.smoke)
