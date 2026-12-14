"""Run the predeclared R3 triplets or independently verify a completed directory offline."""
import argparse
from collections import Counter
from hashlib import sha256
from itertools import permutations
import json
from pathlib import Path
from random import Random
from statistics import median, quantiles
import sys


ROOT = Path(__file__).resolve().parents[1]
ARMS = ("disjoint", "branch", "adaptive-branch")


def design(smoke):
    jobs = {}
    for group, count, start in (("primary", 6, 914620), ("two-slots", 2, 914626), ("scoped", 2, 914626)):
        if smoke and group != "scoped":
            continue
        full = group == "scoped"
        for i in range(1 if smoke else count):
            order = list(permutations(ARMS))[i] if group == "primary" else (ARMS[::-1] if i else ARMS)
            jobs["smoke" if smoke else f"{group}-{i}"] = dict(
                rates=[10 if smoke else 48 if full else 72], seconds=1 if smoke else 8, clients=32,
                policies=list(order), seed=614311 if smoke else start + i, full=full, subscriptions=full,
                mix=["fast", "catalog", "slow", "cancel", "stream"] if full else ["fast", "slow", "fast", "catalog"],
                slow_slots=2 if group == "two-slots" else 1, fast_slots=4, active=5, queue=16,
                queue_ms=350, deadline_ms=650, slow_ms=80, fast_ms=4, burst=1, tail_ms=0,
                actor_limit=8, producer_ms=12 if full else 25, consumer_ms=18 if full else 0,
                fixed_concurrency=False, phase_audit=False, fault_delay_ms=0, telemetry="off", require_complete=smoke)
    return jobs


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")


def require(ok, detail):
    if not ok:
        raise ValueError(f"R3 verification failed at {detail}")


def outcomes(rows, seconds):
    latencies = [r["offer_to_result_us"] for r in rows if r.get("semantic_success")]
    tails = quantiles(latencies, n=100, method="inclusive") if len(latencies) > 1 else None
    return {"offered": len(rows), "sent": sum(r["sent"] for r in rows), "semantic_success": len(latencies),
            "goodput_per_s": len(latencies) / seconds, "deadline_success": sum(r.get("deadline_success", False) for r in rows),
            "success_p95_us": tails[94] if tails else None, "success_p99_us": tails[98] if tails else None,
            "client": dict(Counter(r["client"] for r in rows)),
            "rejections": dict(Counter(r.get("reason") or "unspecified" for r in rows if r.get("status") == 503))}


def observe(arm, plan, job):
    rows, events, summary, metrics, initial = (read(arm / (file + ".json")) for file in
        ("requests", "dispatch", "summary", "metrics", "initial-metrics"))
    for i, (request, row) in enumerate(zip(plan, rows, strict=True)):
        require(row["id"] == i and all(row[k] == request[k] for k in ("kind", "id", "actor", "step")), arm)
        require(row["client"] != "invalid_response" and row.get("deadline_success", False) ==
                (row.get("semantic_success", False) and row["offer_to_result_us"] <= job["deadline_ms"] * 1000), arm)
    require(all(not metrics["mcpguard_" + k] for k in ("proxy_active_requests", "proxy_queued_requests",
                                                       "proxy_request_contexts", "upstream_requests")), arm)
    require(summary["policy"] == arm.name and summary["planned"] == len(plan), arm)
    for route, limit in (("documents", job["slow_slots"]), ("operations", job["fast_slots"])):
        key = '{server="' + route + '"}'
        require(not metrics["mcpguard_upstream_slots" + key] and metrics["mcpguard_upstream_slots_peak" + key] <= limit, arm)
        for field, suffix in (("occupied_ns", "occupied_ns_total"), ("acquisitions", "acquisitions_total")):
            counter = "mcpguard_upstream_slot_" + suffix + key
            require(summary["slots"][route][field] == metrics[counter] - initial[counter], counter)
    failed_lists = preflight = 0
    dispatch = Counter()
    for event in events:
        require(0 <= event["id"] < len(plan), arm)
        row = rows[event["id"]]
        require(row["sent"] and event["method"] in ("tools/call", "tools/list"), arm)
        dispatch[event["server"] + ":" + event["method"]] += 1
        if row["kind"] == "catalog":
            require(event["method"] == "tools/list", arm)
            failed_lists += int(not row["semantic_success"])
        elif event["method"] == "tools/list":
            preflight += 1
    require(dispatch == summary["upstream_dispatches"], arm)
    require(len(events) == metrics["mcpguard_upstream_duration_us_count"] - initial["mcpguard_upstream_duration_us_count"], arm)
    observed = {}
    for kind, reference in [("all", summary["all"]), *summary["classes"].items()]:
        subset = [r for r in rows if kind == "all" or r["kind"] == kind]
        result = outcomes(subset, job["seconds"])
        require(all(reference[k] == v for k, v in result.items()), arm / kind)
        observed[kind] = result
    actors = {}
    if job["full"]:
        for actor in (0, 1):
            subset = [r for r in rows if r["actor"] == actor]
            actors[str(actor)] = {kind: outcomes([r for r in subset if kind == "all" or r["kind"] == kind],
                                                 job["seconds"]) for kind in observed}
    resources = summary["resources"]
    return dict(observed=observed, actors=actors, failed_catalog_dispatches=failed_lists,
                dispatches=len(events), dispatch_by_route=dispatch, preflights=preflight, slots=summary["slots"],
                cpu_ticks=resources["after"]["cpu_ticks"] - resources["before"]["cpu_ticks"],
                rss_peak_kib=resources["after"]["peak_rss_kib"])


def compare(group, reference):
    left, right = group[reference], group[ARMS[-1]]
    a, b = left["observed"], right["observed"]
    result = {k: right[k] - left[k] for k in ("failed_catalog_dispatches", "dispatches", "preflights", "cpu_ticks")}
    for kind in a:
        require(a[kind]["offered"] == b[kind]["offered"] > 0, kind)
        for field in ("semantic_success", "deadline_success"):
            result[kind + "_" + field + "_fraction"] = (b[kind][field] - a[kind][field]) / a[kind]["offered"]
        for field in ("goodput_per_s", "success_p95_us", "success_p99_us"):
            x, y = a[kind][field], b[kind][field]
            result[kind + "_" + field] = y - x if x is not None and y is not None else None
    return result


def evaluate(groups):
    pairs = {name: {arm: compare(group, arm) for arm in ARMS[:2]} for name, group in groups.items()}
    if list(groups) == ["smoke"]:
        return {"functional": True, "criterion_met": None, "differences": pairs}
    primary = [pairs[f"primary-{i}"] for i in range(6)]
    misses = {}
    for i in range(6):
        for arm, observed in groups[f"primary-{i}"].items():
            row = observed["observed"]["all"]
            misses[f"primary-{i}/{arm}"] = sum(row["client"].get(k, 0) for k in ("capacity_miss", "schedule_miss")) / row["offered"]
    changes = {arm: {key: median(row[arm][key] for row in primary) for key in primary[0][arm]
                     if all(row[arm][key] is not None for row in primary)} for arm in ARMS[:2]}
    values = [row["branch"]["failed_catalog_dispatches"] for row in primary]
    rng = Random(927514)
    cuts = quantiles([median(rng.choices(values, k=6)) for _ in range(2000)], n=40, method="inclusive")
    relative = changes["branch"]
    meets = (relative["failed_catalog_dispatches"] < 0 and relative["fast_goodput_per_s"] >= -1 and
             relative["all_goodput_per_s"] >= -1 and relative["catalog_semantic_success_fraction"] >= -.05 and
             relative["slow_semantic_success_fraction"] >= -.05 and relative["all_deadline_success_fraction"] >= -.05 and
             changes["disjoint"]["fast_goodput_per_s"] >= 1)
    return {"criterion_met": None if max(misses.values()) > .02 else meets, "client_miss_fractions": misses,
            "failed_catalog_dispatches_interval_95": [cuts[0], cuts[-1]], "primary_medians": changes, "differences": pairs}


def check_group(folder, job, spec):
    manifest = read(folder / "manifest.json")
    for path, expected in manifest.pop("sha256").items():
        require(digest(folder / path) == expected, folder / path)
    require(manifest == read(folder / "design.json") and all(manifest[k] == v for k, v in job.items()), folder)
    require(all(manifest[k] == spec[k] for k in ("gateway_sha256", "runner_sha256", "source_tree_sha256")), folder)
    plan = read(folder / "plan.json")
    require(digest(folder / "plan.json") == manifest["plan_sha256"] and len(plan) == job["rates"][0] * job["seconds"], folder)
    return {arm: observe(folder / arm, plan, job) for arm in ARMS}


def measure(output, binary, expected, smoke):
    sys.path.insert(0, str(ROOT / "tests/integration"))
    import l1_capacity
    binary = binary.resolve(strict=True)
    require(digest(binary) == expected, binary)
    spec = dict(gateway_sha256=expected, source_tree_sha256=l1_capacity.tree_hash(), smoke=smoke, jobs=design(smoke),
                runner_sha256=digest(Path(l1_capacity.__file__)), analysis_sha256=digest(Path(__file__)),
                rules_sha256=digest(ROOT / "docs/r3-admission.md"))
    output.mkdir()
    write(output / "design.json", spec)
    groups = {}
    for name, job in spec["jobs"].items():
        print("begin", name, flush=True)
        folder = output / name
        l1_capacity.run(argparse.Namespace(**job, output=folder, gateway=binary), folder)
        groups[name] = check_group(folder, job, spec)
        print("verified", name, flush=True)
    require(digest(binary) == expected, binary)
    write(output / "observed.json", groups)
    write(output / "paired.json", evaluate(groups))
    write(output / "manifest.json", {p.relative_to(output).as_posix(): digest(p) for p in sorted(output.rglob("*")) if p.is_file()})


def verify(output):
    spec = read(output / "design.json")
    require(spec["analysis_sha256"] == digest(Path(__file__)) and spec["jobs"] == design(spec["smoke"]), output)
    require(spec["rules_sha256"] == digest(ROOT / "docs/r3-admission.md"), "predeclared rules")
    for path, expected in read(output / "manifest.json").items():
        require(digest(output / path) == expected, output / path)
    observed = {name: check_group(output / name, job, spec) for name, job in spec["jobs"].items()}
    outcome = evaluate(observed)
    require(read(output / "observed.json") == observed and read(output / "paired.json") == outcome, output)
    print(json.dumps({k: v for k, v in outcome.items() if k != "differences"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for command in ("measure", "smoke", "verify"):
        cmd = sub.add_parser(command)
        cmd.add_argument("directory", type=Path)
        if command != "verify":
            cmd.add_argument("gateway", type=Path)
            cmd.add_argument("sha256")
    args = parser.parse_args()
    if args.mode == "verify":
        verify(args.directory)
    else:
        measure(args.directory, args.gateway, args.sha256, args.mode == "smoke")
