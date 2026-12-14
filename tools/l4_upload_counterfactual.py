"""Offline E+ comparison with cross-run evidence checks and exact OTLP-body accounting."""
import argparse
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from tools.o7_spool import candidates, collector_rows


UPLOAD = "mcp.transport.uploaded_bytes"
REQUIRED = ("mcp.upstream.name", "mcp.transport.result", "mcp.transport.phase",
            "mcp.transport.submitted", "mcp.transport.response_headers")
OPTIONAL = ("http.response.status_code", "mcp.upstream.tool_error")
BUDGET = 24576


def size(document):
    # The tracked json-c serializer escapes slashes, including those in string values.
    return len(json.dumps(document, ensure_ascii=False, separators=(",", ":")).replace("/", "\\/").encode())


def body_size(spans):
    resources = {"attributes": [{"key": "service.name", "value": {"stringValue": "mcpguard"}}]}
    scope = {"scope": {"name": "mcpguard.trace"}, "spans": spans}
    return size({"resourceSpans": [{"resource": resources, "scopeSpans": [scope]}]})


def failure(spans):
    upstream = [s for s in spans if s["name"] == "mcp.upstream.request"]
    roots = [s for s in spans if s["name"] == "mcp.gateway.receive"]
    if len(roots) != 1 or len(upstream) > 1:
        raise ValueError("ambiguous_or_missing_request")
    if not upstream or upstream[0]["status"]["code"] != 2:
        return None
    if upstream[0].get("parentSpanId") != roots[0]["spanId"]:
        raise ValueError("orphan_upstream")
    return upstream[0]


def copied_value(original, donor, audit):
    if not donor or len(audit) != 1 or not audit[0]["failed"]:
        raise ValueError("missing_or_ambiguous_donor")
    e, g = [next(collector_rows([{"accepted": True, "spans": [item]}]))["attributes"] for item in (original, donor)]
    logged = audit[0]["attributes"]
    # collector_rows omits transport.phase from the diagnostic projection, so read it on the wire.
    for event, fields in ((original, e), (donor, g)):
        for attr in event["attributes"]:
            if attr["key"] == "mcp.transport.phase":
                fields[attr["key"]] = attr["value"]["stringValue"]
    if any(key not in e or key not in g or key not in logged for key in REQUIRED):
        raise ValueError("incomplete_donor_signature")
    if any(e.get(key) != g.get(key) or g.get(key) != logged.get(key) for key in REQUIRED + OPTIONAL):
        raise ValueError("conflicting_observations")
    if type(g.get(UPLOAD)) is not int or g[UPLOAD] < 0 or logged.get(UPLOAD) != g[UPLOAD]:
        raise ValueError("uncorroborated_upload_value")
    return g[UPLOAD]


def score(selected, truth, *, hide_upload=False):
    rows = list(collector_rows([{"accepted": True, "spans": item} for item in selected]))
    if hide_upload:
        for row in rows:
            row["attributes"].pop(UPLOAD, None)
    predictions = candidates(rows)
    correct = alarms = 0
    for guess in predictions:
        expected = truth[guess["trace_id"]]
        identified = {(row["server"], row["boundary"]) for row in guess["candidates"] if row["evidence"] == "observed"}
        site = {"connect_failure": "closed", "authentication_denied": "gateway"}.get(expected, "documents")
        correct += guess["status"] == "HEALTHY" if expected == "healthy" else identified == {(site, expected)}
        alarms += expected == "healthy" and bool(identified)
    return {"exact": correct, "healthy_false_alarms": alarms, "included_groups": len(selected), "cases": len(truth)}


def analyze(root, seed, hashes):
    def read(name):
        path = f"{seed}/{name}"
        raw = (root / path).read_bytes()
        if sha256(raw).hexdigest() != hashes[path]:
            raise ValueError(f"Artifact digest mismatch: {path}")
        return raw

    groups, consumed = {}, {}
    clients = {}
    plan = json.loads(read("plan.json"))["trace_ids"]
    for arm in "EFG":
        clients[arm] = {row["trace"]: row["status"] for row in json.loads(read(f"{arm}/client.json"))}
        if list(clients[arm]) != plan:
            raise ValueError("Client request order does not match the plan")
        if arm == "F":
            continue
        groups[arm], consumed[arm] = {}, 0
        batches = json.loads(read(f"{arm}/collector.json"))
        sizes = json.loads(read(f"{arm}/body-sizes.json"))
        for number, (batch, actual) in enumerate(zip(batches, sizes, strict=True)):
            if bool(batch["accepted"]) != (number >= 5):
                raise ValueError("Expected exactly five refused priming attempts before data")
            if not batch["accepted"]:
                consumed[arm] += actual
                continue
            spans = batch["spans"]
            identity, = {item["traceId"] for item in spans}
            if identity in groups[arm] or identity not in plan or body_size(spans) != actual:
                raise ValueError("Invalid membership or OTLP encoding")
            groups[arm][identity] = spans
    audit = defaultdict(list)
    for line in read("F/audit.jsonl").splitlines():
        item = json.loads(line)
        if item["event"] == "mcp.upstream.request":
            audit[item["trace_id"]].append(item)
    augmented = deepcopy(groups["E"])
    alignments = []
    for identity, spans in list(augmented.items()):
        record = {"trace_id": identity}
        try:
            current = failure(spans)
            if not current:
                record["status"] = "no_failed_upstream"
            else:
                if len({clients[arm][identity] for arm in "EFG"}) != 1:
                    raise ValueError("mismatched_client_status")
                donor = failure(groups["G"].get(identity, []))
                uploaded = copied_value(current, donor, audit[identity])
                record.update(source_span=donor["spanId"], destination_span=current["spanId"],
                              audit_span=audit[identity][0]["span_id"], upload_bytes=uploaded,
                              original_span_bytes=size(current))
                current["attributes"].append({"key": UPLOAD, "value": {"intValue": str(uploaded)}})
                if size(current) > 1024:
                    current["attributes"].pop()
                    record["status"] = "would_exceed_1024_original_fields_kept"
                else:
                    record.update(status="augmented", augmented_span_bytes=size(current))
        except ValueError as error:
            record.update(status="excluded_unconfirmed", reason=str(error))
            del augmented[identity]
        alignments.append(record)
    groups["E+"], consumed["E+"] = augmented, consumed["E"]
    truth = json.loads(read("truth.json"))
    summaries, prefix_ids = {}, {}
    for arm, by_id in groups.items():
        used = consumed[arm]
        members = []
        for identity, spans in by_id.items():
            amount = body_size(spans)
            if used + amount > BUDGET:
                break
            used += amount
            members.append(identity)
        prefix_ids[arm] = members
        prefix = [by_id[key] for key in members]
        summaries[arm] = {"full_bytes": consumed[arm] + sum(map(body_size, by_id.values())),
                          "full": score(list(by_id.values()), truth), "body_prefix_bytes": used,
                          "body_prefix": score(prefix, truth), "body_prefix_members": members,
                          "prefix_without_upload_same_cost": score(prefix, truth, hide_upload=True),
                          "maximum_span_bytes": max(size(span) for group in by_id.values() for span in group)}
    common = set.intersection(*(set(items) for items in prefix_ids.values()))
    for arm, by_id in groups.items():
        summaries[arm]["common_membership"] = score([by_id[key] for key in common], truth)
    return {"seed": seed, "body_budget": BUDGET, "alignment": alignments, "arms": summaries}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    manifest = json.loads((args.directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["o7_sha256"] != sha256(Path(__file__).with_name("o7_spool.py").read_bytes()).hexdigest():
        raise ValueError("O7 digest differs from the measured experiment")
    print(json.dumps([analyze(args.directory, seed, manifest["sha256"]) for seed in (764391, 882419)], indent=2))
