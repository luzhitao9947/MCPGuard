"""Closed-window tail selectors for already metered, single-trace OTLP POSTs.

Independent implementations of OTel status_code and the UniSage edge-only
fallback. The shared whole-POST budget adapter is specific to this experiment.
References and source versions are in docs/r5-external-baselines.md.
"""
from collections import defaultdict
from math import exp, tanh
from statistics import fmean, stdev


def matches_status(spans, codes):
    """OTLP UNSET, OK and ERROR are 0, 1 and 2, respectively."""
    return any(span.get("status", {}).get("code", 0) in codes for span in spans)


def features(spans):
    # Single emitter (MCPGuard). The OTLP operation name identifies a service-operation pair.
    parents, names, elapsed = {}, {}, defaultdict(list)
    for span in spans:
        sid = span["spanId"]
        start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
        if sid in names or end < start:
            raise ValueError("duplicate span or negative duration")
        parents[sid] = span.get("parentSpanId")
        names[sid] = span["name"]
        elapsed[span["name"]].append((end - start) / 1000)
    paths, covered = set(), set()
    for leaf in names.keys() - set(parents.values()):
        path = set()
        sid = leaf
        while sid in names:
            if sid in path:
                raise ValueError("cyclic span ancestry")
            path.add(sid)
            sid = parents[sid]
        paths.add(frozenset(names[node] for node in path))
        covered.update(path)
    if not paths or len(covered) != len(names):
        raise ValueError("missing or cyclic span path")
    return paths, elapsed


def fit_reference(reference):
    """Fit the untransformed duration reference from prior single-emitter spans."""
    groups, durations, paths = defaultdict(list), defaultdict(list), set()
    if not 0 < len(reference) <= 2048:
        raise ValueError("expect 1..2048 prior spans")
    for span in reference:
        groups[span["traceId"]].append(span)
    for spans in groups.values():
        if len(spans) > 64:
            raise ValueError("oversize reference trace")
        prior, elapsed = features(spans)
        paths.update(prior)
        for key, values in elapsed.items():
            durations[key].extend(values)
    stats = {key: (fmean(v), max(stdev(v) if len(v) > 1 else 0, 1e-6)) for key, v in durations.items()}
    return paths, stats


def edge_score(spans, model):
    """UniSage v3, Eq. 1. Return the score and its latency tie breaker."""
    prior, stats = model
    paths, elapsed = features(spans)
    similarity = max(len(a & b) / len(a | b) for a in paths for b in prior)
    z = max((abs(fmean(v) - stats[k][0]) / stats[k][1] for k, v in elapsed.items() if k in stats),
            default=None)
    latency = 0 if z is None else 1 / (1 + exp(0.5 * (5 - z)))
    return max(latency, tanh(1 - similarity)), z or 0


def select(batches, policy, *, reference=(), byte_limit=None, span_limit=None):
    """Return original batches in selection order. Reference is a flat list of prior spans."""
    if policy not in ("unisage-edge", "otel-error"):
        raise ValueError("unknown policy")
    if any(x is not None and (type(x) is not int or x < 0) for x in (byte_limit, span_limit)):
        raise ValueError("invalid budget")
    if len(reference) > 2048 or len(batches) > 128 or sum(len(b["spans"]) for b in batches) > 2048:
        raise ValueError("window too large")
    seen = set()
    for batch in batches:
        spans = batch["spans"]
        if (batch.get("accepted") is not True or not 0 < len(spans) <= 64 or
                type(batch["bytes"]) is not int or not 0 < batch["bytes"] <= 1048576):
            raise ValueError("expected a received and metered POST")
        traces = {s["traceId"] for s in spans}
        if len(traces) != 1 or seen & traces or len({s["spanId"] for s in spans}) != len(spans):
            raise ValueError("expected a single unsplit trace with unique spans per POST")
        seen.update(traces)
    if reference and batches:
        if (seen & {s["traceId"] for s in reference} or
                max(int(s["endTimeUnixNano"]) for s in reference) >
                min(int(s["startTimeUnixNano"]) for b in batches for s in b["spans"])):
            raise ValueError("reference overlaps the incoming window")
    if policy == "otel-error":
        order = [b for b in batches if matches_status(b["spans"], {2})]
    else:
        model = fit_reference(reference)
        order = sorted(batches, key=lambda b: edge_score(b["spans"], model), reverse=True)
    kept = []
    for batch in order:
        size, count = batch["bytes"], len(batch["spans"])
        if (byte_limit is not None and size > byte_limit) or (span_limit is not None and count > span_limit):
            continue
        kept.append(batch)
        if byte_limit is not None:
            byte_limit -= size
        if span_limit is not None:
            span_limit -= count
    return kept
