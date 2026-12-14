"""Reconcile archived R5 windows and report separate evidence and system Pareto sets."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from tools.o7_spool import candidates, collector_rows
from tools.r5_development import digest, score
from tools.r5_relay import PROTOCOL, ROOT, critical, observations, packet, project
from tools.r5_sampling import select


EVIDENCE = ("first_bytes", "second_bytes", "audit_bytes", "spool_allocated_bytes")
SYSTEM = EVIDENCE + ("cpu_ns", "peak_rss_kib", "oracle_peak_rss_kib", "join_cpu_ns", "gateway_cpu_ns", "gateway_peak_rss_kib",
                     "gateway_reactor_lag_peak_us", "business_p99_ns")


def frontier(points, costs):
    def dominates(a, b):
        return (a["exact"] >= b["exact"] and all(a[k] <= b[k] for k in costs) and
                (a["exact"] > b["exact"] or any(a[k] < b[k] for k in costs)))

    better = {arm: sorted(name for name, other in points.items() if dominates(other, point))
              for arm, point in points.items()}
    return {"minimize": costs, "maximize": "exact", "frontier": sorted(k for k, v in better.items() if not v),
            "dominated_by": {k: v for k, v in better.items() if v}}


def check_file(metrics, blob, limit):
    if (metrics["bytes"] != len(blob) or metrics["sha256"] != sha256(blob).hexdigest()
            or not len(blob) <= metrics["allocated"] <= limit):
        raise ValueError("stored evidence does not match the limit or digest")


def reconcile(row, limits, inputs, ids, reference, audit):
    arm = row["arm"]
    encoding = "G" if arm.startswith("G") else arm
    first, second = row["first"], row["second"]
    framed, local = bytearray(), bytearray()
    staged, expected = [], []
    spans_left, body_left = limits["span"], limits["first"]
    for trace, group in zip(ids, inputs, strict=True):
        if arm in ("F", "G-audit") and len(local) + len(audit[trace]) <= limits["audit"]:
            local.extend(audit[trace])
        if arm == "B-critical":
            group = [s for s in group if critical(s)]
        if not group or (arm == "C-error-group" and not any(map(critical, group))):
            continue
        projected = [project(s, encoding) for s in group]
        body = packet(projected)
        if len(group) > spans_left or len(body) > body_left:
            continue
        spans_left -= len(group)
        body_left -= len(body)
        status = 503 if ids.index(trace) + 1 in limits.get("refuse", [5]) else 200
        receipt = {"trace": trace, "bytes": len(body), "http": status, "sha256": sha256(body).hexdigest(),
                   "spans": len(group)}
        expected.append(receipt)
        if status == 200 and len(framed) + 4 + len(body) <= limits["disk"]:
            framed.extend(len(body).to_bytes(4, "big") + body)
            staged.append({"accepted": True, "bytes": len(body), "spans": projected, "receipt": receipt})
    if expected != first:
        raise ValueError("first-hop receipts do not match the permitted sequence")
    check_file(row["disk"], framed, limits["disk"])
    check_file(row["audit"], local, limits["audit"])
    policy = arm.removeprefix("G+")
    if policy in ("unisage-edge", "otel-error"):
        chosen = select(staged, policy, reference=[project(s, encoding) for s in reference], byte_limit=limits["second"])
    else:
        remaining, chosen = limits["second"], []
        for b in staged:
            if b["bytes"] <= remaining:
                chosen.append(b)
                remaining -= b["bytes"]
    if second != [b["receipt"] for b in chosen] or sum(r["bytes"] for r in second) > limits["second"]:
        raise ValueError("invalid forwarded batch, identity, order or budget")
    merged = [*collector_rows(chosen), *(json.loads(line) for line in local.splitlines())]
    if candidates(merged) != row["predictions"]:
        raise ValueError("diagnosis disagrees with the delivered evidence")
    cpu = row["cpu_components_ns"]
    if row["oracle_input_bytes"] != len(local) + 2 + max(0, len(second) - 1) + sum(b["bytes"] for b in second):
        raise ValueError("unexpected bytes at process boundary")
    if not 0 < cpu["join"] + cpu["o7"] <= row["oracle_cpu_ns"] or row["oracle_peak_rss_kib"] <= 0:
        raise ValueError("unobserved classifier cost")
    if not 0 < sum(cpu.values()) <= row["cpu_ns"] or min(cpu.values()) < 0 or row["peak_rss_kib"] <= 0:
        raise ValueError("inconsistent CPU or RSS record")
    return {"first_bytes": sum(b["bytes"] for b in first), "second_bytes": sum(b["bytes"] for b in second),
            "first_spans": sum(b["spans"] for b in first), "second_spans": sum(b["spans"] for b in second),
            "first_refused": sum(b["http"] != 200 for b in first), "audit_bytes": len(local),
            "spool_bytes": len(framed), "spool_allocated_bytes": row["disk"]["allocated"],
            "cpu_ns": row["cpu_ns"], "peak_rss_kib": row["peak_rss_kib"], "join_cpu_ns": cpu["join"],
            "oracle_cpu_ns": row["oracle_cpu_ns"], "oracle_peak_rss_kib": row["oracle_peak_rss_kib"],
            "oracle_input_bytes": row["oracle_input_bytes"], "oracle_roundtrip_ns": row["oracle_roundtrip_ns"],
            "cpu_components_ns": cpu}


def analyze(directory):
    source, run = directory / "source", directory / "relay"
    spec = json.loads(PROTOCOL.read_text())
    manifest = json.loads((source / "manifest.json").read_text())
    checks = json.loads((run / "manifest.json").read_text())
    if manifest["gateway_sha256"] != spec["gateway_sha256"] or digest(PROTOCOL) != manifest["design_sha256"]:
        raise ValueError("wrong acquisition identity")
    paths = [run / "journal.jsonl", run / "scores.json", source / "manifest.json", PROTOCOL,
             *(ROOT / "tools" / (n + ".py") for n in ("r5_relay", "r5_sampling", "r5_development", "r6_oracle", "o7_spool",
                                                       "fault_diagnosis", "trace_report", "r5_capture"))]
    # The original validation preceded parameterised holdout windows.
    frozen = PROTOCOL.parent / "frozen"
    if checks["r5_capture.py"] == "a7a745a2a437d6d88d88f5d91addffe3e394e9e876b9d858dab0de165d478f3b":
        paths = [frozen / p.name if p.name in ("r5_capture.py", "r5_relay.py") else p for p in paths]
    if checks != {p.name: digest(p) for p in paths} or checks["r5_capture.py"] != manifest["capture_runner_sha256"]:
        raise ValueError("measurement manifest mismatch")
    if any(digest(source / name) != value for name, value in manifest["sha256"].items()):
        raise ValueError("source evidence changed")
    inputs, ids, reference = observations(source, manifest["warm"])
    labels = json.loads((source / "truth.json").read_text())["labels"]
    if set(ids) != labels.keys():
        raise ValueError("unexpected trace identities")
    audit = defaultdict(bytes)
    for raw in (source / "source.jsonl").read_bytes().splitlines(keepends=True):
        audit[json.loads(raw)["trace_id"]] += raw
    trials = [json.loads(line) for line in (run / "journal.jsonl").read_text().splitlines()]
    if Counter((r["budget"], r["arm"]) for r in trials) != Counter((b, a) for b in spec["limits"] for a in spec["arms"]):
        raise ValueError("missing or duplicate arm")
    common = {k: manifest[k] for k in SYSTEM if k.startswith(("business_", "gateway_"))}
    windows = defaultdict(dict)
    scores = json.loads((run / "scores.json").read_text())
    for row, recorded in zip(trials, scores, strict=True):
        key, name = row["budget"], row["arm"]
        limits = {**spec["default_limits"], **spec["limits"][key]}
        point = reconcile(row, limits, inputs, ids, reference, audit)
        measured = score(row["predictions"], labels)
        if recorded != {"budget": key, "arm": name, **measured}:
            raise ValueError("scoring mismatch")
        windows[key][name] = {**common, **point, **measured}
    return {"analyzer_sha256": digest(Path(__file__)), "measurement_manifest_sha256": digest(run / "manifest.json"),
            "common_capture": common, "validation_only": True, "measurements": len(trials),
            "windows": {k: {"points": points, "evidence": frontier(points, EVIDENCE),
                            "system": frontier(points, SYSTEM)} for k, points in windows.items()}}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    result = analyze(args.directory)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(result["measurements"], "receipt sets reconciled")
