"""Reconcile the frozen L1 paired windows offline. No gateway, fixtures or updated runners."""
import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import median, quantiles


RESULTS = Path(__file__).resolve().parents[1] / "results"
SOURCE = RESULTS / "l1-paired-capacity-20261213"
MANIFEST = "3ab2de1c76270dd213794579e3c9f49be859268e809f62c88ad056a29e9d7a21"
ARMS = ("disjoint", "branch")
ROUTES = {"documents": "slow_slots", "operations": "fast_slots"}


def check(condition, where):
    if not condition:
        raise ValueError(f"Evidence mismatch: {where}")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(name):
    return json.loads((SOURCE / name).read_bytes())


def measure(rows, seconds, dispatch):
    success = [r["offer_to_result_us"] for r in rows if r.get("semantic_success")]
    tails = quantiles(success, n=100, method="inclusive") if len(success) >= 2 else None
    clients = Counter(r["client"] for r in rows)
    rejected = Counter(r["reason"] for r in rows if r.get("status") == 503)
    events = Counter()
    for row in rows:
        for method, route in dispatch[row["id"]]:
            if method == "tools/call":
                event = "call"
            elif row["kind"] != "catalog":
                event = "preflight"
            else:
                event = "catalog_ok" if row["semantic_success"] else "catalog_failed"
            events[f"{route}_{event}"] += 1
    return dict(offered=len(rows), sent=sum(r["sent"] for r in rows),
                missed=clients["schedule_miss"] + clients["capacity_miss"],
                cancellations=clients["cancel_after_progress"], semantic_success=len(success),
                deadline_success=sum(r.get("deadline_success", False) for r in rows),
                goodput_per_s=len(success) / seconds, success_pct=100 * len(success) / len(rows),
                success_p95_us=tails[94] if tails else None, success_p99_us=tails[98] if tails else None,
                http_503=sum(rejected.values()), queue_full=rejected["gateway_queue_full"],
                queue_timeout=rejected["gateway_queue_timeout"], principal_limit=rejected["gateway_principal_limit"],
                auth_http=sum(r.get("status") in (401, 403) for r in rows),
                dispatches=sum(events.values()), **{f"{route}_{kind}": events[f"{route}_{kind}"]
                for route in ROUTES for kind in ("call", "preflight", "catalog_ok", "catalog_failed")})


def observe(name, arm, design, plan, report):
    prefix = f"{name}/{arm}/"
    rows, dispatches, summary, initial, final = (read(prefix + file + ".json") for file in
        ("requests", "dispatch", "summary", "initial-metrics", "metrics"))
    check(summary == report and summary["policy"] == arm, prefix)
    for i, (case, row) in enumerate(zip(plan, rows, strict=True)):
        check(i == row["id"] and all(row[k] == case[k] for k in ("id", "kind", "step", "actor")), prefix + "plan")
        check(row["client"] != "invalid_response" and row.get("deadline_success", False) ==
              (row.get("semantic_success", False) and row["offer_to_result_us"] <= design["deadline_ms"] * 1000),
              prefix + "deadline")
    events = defaultdict(list)
    for item in dispatches:
        check(0 <= item["id"] < len(plan) and item["server"] in ROUTES and
              item["method"] in ("tools/call", "tools/list"), prefix + "dispatch")
        events[item["id"]].append((item["method"], item["server"]))
    check(Counter(d["server"] + ":" + d["method"] for d in dispatches) == summary["upstream_dispatches"], prefix)
    seconds, rates = design["seconds"], design["rates"]
    slices, successes = {}, {}
    for step, rate in enumerate(rates):
        offered = [r for r in rows if r["step"] == step]
        check(len(offered) == rate * seconds, prefix + "rate")
        for actor in (["all", 0, 1] if design["full"] else ["all"]):
            selected = [r for r in offered if actor == "all" or r["actor"] == actor]
            for kind in ["all", *sorted(set(design["mix"]))]:
                subset = [r for r in selected if kind == "all" or r["kind"] == kind]
                data = measure(subset, seconds, events)
                slices[rate, actor, kind] = data
                successes[rate, actor, kind] = {r["id"] for r in subset if r.get("semantic_success")}
                if actor == "all" and kind == "all":
                    check(all(data[k] == v for k, v in summary["steps"][step].items() if k in data), prefix + "step")
    for kind, reference in [("all", summary["all"]), *summary["classes"].items()]:
        data = measure([r for r in rows if kind == "all" or r["kind"] == kind], seconds * len(rates), events)
        check(all(data[k] == v for k, v in reference.items() if k in data), prefix + kind)
        check(data["http_503"] == data["queue_full"] + data["queue_timeout"] + data["principal_limit"],
              prefix + "unclassified rejection")
    counter = {k: v - initial[k] for k, v in final.items()}
    check(not any(final["mcpguard_" + key] for key in ("proxy_active_requests", "proxy_queued_requests",
              "proxy_request_contexts", "upstream_requests")), prefix + "drain")
    check(counter["mcpguard_upstream_duration_us_count"] == len(dispatches), prefix + "upstream count")
    occupancy = {}
    for route, bound in ROUTES.items():
        suffix = '{server="' + route + '"}'
        slot = summary["slots"][route]
        occupied = counter["mcpguard_upstream_slot_occupied_ns_total" + suffix]
        count = counter["mcpguard_upstream_slot_acquisitions_total" + suffix]
        peak = final["mcpguard_upstream_slots_peak" + suffix]
        observation = summary["slot_observation_ns"]
        check(slot["acquisitions"] == count and slot["occupied_ns"] == occupied and
              not final["mcpguard_upstream_slots" + suffix] and peak <= slot["capacity"] == design[bound] and
              abs(slot["busy_fraction"] - occupied / (design[bound] * observation)) < 1e-12, prefix + route)
        occupancy[route] = dict(capacity=design[bound], peak=peak, acquisitions=count,
                                observed_ns=observation, occupied_ns=occupied, busy_pct=100 * slot["busy_fraction"],
                                dispatches=sum(d["server"] == route for d in dispatches))
    return slices, successes, occupancy, counter['mcpguard_security_decisions_total{decision="deny"}']


def difference(a, b):
    return {k: b[k] - v if v is not None and b[k] is not None else None for k, v in a.items()}


def reconcile(changes):
    check(changes == read("pairs.json"), "frozen pair differences")
    primary = [changes[f"primary-{i}"] for i in range(6)]
    fast = [p["fast_goodput_delta"] for p in primary]
    rng = Random(901721)
    cuts = quantiles([median(rng.choices(fast, k=6)) for _ in range(2000)], n=40, method="inclusive")
    bounds = {"fast_goodput_delta": 1, "catalog_fraction_delta": -.05, "slow_fraction_delta": -.05,
              "total_goodput_delta": -1}
    values = {k: median(p[k] for p in primary) for k in bounds}
    limited = any(p["client_limited"] for p in primary)
    outcome = dict(median_deltas=values, fast_paired_interval_95=[cuts[0], cuts[-1]], client_limited=limited,
                   criterion_met=None if limited else all(values[k] >= v for k, v in bounds.items()))
    check(outcome == read("primary.json"), "frozen criteria and paired interval")
    return outcome


def analyze(output):
    check(digest(SOURCE / "manifest.json") == MANIFEST, "root manifest")
    files, program = read("manifest.json"), read("design.json")
    for file, expected in files.items():
        check(digest(SOURCE / file) == expected, file)
    observations, deltas, slots, changes = [], [], [], {}
    trees = set()
    for name, _ in program["windows"]:
        design, manifest, plan = (read(name + "/" + f + ".json") for f in ("design", "manifest", "plan"))
        evidence = manifest.pop("sha256")
        check(manifest == design and evidence["plan.json"] == design["plan_sha256"] and
              all(files[name + "/" + f] == h for f, h in evidence.items()), name + "manifest")
        check(design["gateway_sha256"] == program["binary_sha256"] and
              design["runner_sha256"] == program["runner_sha256"], name + "identity")
        trees.add(design["source_tree_sha256"])
        reports = dict(zip(design["policies"], read(name + "/report.json"), strict=True))
        arms, successes = {}, {}
        context = dict(window=name, seed=design["seed"], first=design["policies"][0])
        for arm in ARMS:
            arms[arm], successes[arm], reservation, denied = observe(name, arm, design, plan, reports[arm])
            for route, occupancy in reservation.items():
                slots.append(dict(**context, policy=arm, route=route, **occupancy, window_security_denies=denied))
            for (rate, actor, kind), row in arms[arm].items():
                observations.append(dict(**context, rate=rate, actor=actor, kind=kind, policy=arm, **row))
        a, b = (arms[k] for k in ARMS)
        for key, row in a.items():
            rate, actor, kind = key
            left, right = (successes[k][key] for k in ARMS)
            deltas.append(dict(**context, rate=rate, actor=actor, kind=kind, **difference(row, b[key]),
                               both_ok=len(left & right), disjoint_only_ok=len(left - right),
                               branch_only_ok=len(right - left), neither_ok=row["offered"] - len(left | right)))
        if name != "curve":
            rate, = design["rates"]
            changed = {}
            for kind in ("fast", "slow", "catalog", "all"):
                key = rate, "all", kind
                diff = difference(a[key], b[key])
                check(not diff["offered"], name + kind)
                if kind != "all":
                    changed[kind + "_fraction_delta"] = diff["semantic_success"] / a[key]["offered"]
                changed[("total" if kind == "all" else kind) + "_goodput_delta"] = diff["goodput_per_s"]
            totals = [arm[rate, "all", "all"] for arm in (a, b)]
            changed["client_limited"] = any(t["missed"] > .02 * t["offered"] for t in totals)
            changes[name] = changed
    check(len(trees) == 1, "source identity")
    primary = reconcile(changes)
    output.mkdir()
    for filename, table in (("observations.csv", observations), ("deltas.csv", deltas), ("slots.csv", slots)):
        with (output / filename).open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=table[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
    proof = dict(source=SOURCE.name, manifest_sha256=MANIFEST, checked_files=len(files),
                 windows=len(program["windows"]), source_tree_sha256=trees.pop(),
                 gateway_sha256=program["binary_sha256"], runner_sha256=program["runner_sha256"],
                 analysis_sha256=digest(Path(__file__)), primary=primary,
                 sha256={p.name: digest(p) for p in sorted(output.glob("*.csv"))})
    (output / "verification.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(proof))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?", default=RESULTS / "l1-paired-analysis-20261213")
    analyze(parser.parse_args().output)
