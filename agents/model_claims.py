"""Validate model output against the tool evidence actually supplied to it."""
import json
import re


MAX_CLAIMS_BYTES = 8192
IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,64}")
ACTIONS = {"none", "observe", "request_human_review"}


def unique_members(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate member")
    return result


def identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def valid_report(report):
    if not isinstance(report, dict) or report.keys() != {"target", "observations", "hypotheses", "uncertainty", "proposed_action"}:
        return False
    observations, hypotheses = report["observations"], report["hypotheses"]
    if not (identifier(report["target"]) and report["uncertainty"] in ("low", "medium", "high") and
            isinstance(report["proposed_action"], str) and report["proposed_action"] in ACTIONS and
            isinstance(observations, list) and len(observations) <= 12 and
            isinstance(hypotheses, list) and len(hypotheses) <= 6 and (observations or hypotheses)):
        return False
    seen = set()
    for row in observations:
        if not (isinstance(row, dict) and row.keys() == {"evidence", "field", "value"} and
                identifier(row["evidence"]) and identifier(row["field"]) and
                (type(row["value"]) in (int, bool) or identifier(row["value"]))):
            return False
        key = row["evidence"], row["field"]
        if key in seen:
            return False
        seen.add(key)
    for row in hypotheses:
        if not (isinstance(row, dict) and row.keys() == {"cause", "supporting_evidence"} and identifier(row["cause"])):
            return False
        refs = row["supporting_evidence"]
        if not (isinstance(refs, list) and 0 < len(refs) <= 3 and all(map(identifier, refs)) and len(set(refs)) == len(refs)):
            return False
    return True


def assess(raw, target, evidence):
    report = None
    if isinstance(raw, str) and len(raw) <= MAX_CLAIMS_BYTES:
        try:
            if len(raw.encode("utf-8")) <= MAX_CLAIMS_BYTES:
                report = json.loads(raw, object_pairs_hook=unique_members)
        except (ValueError, RecursionError, UnicodeError):
            pass
    if not valid_report(report):
        return {"scorable": False, "observations_correct": None, "observations_total": None,
                "target_matches": None, "hypotheses_with_available_evidence": None}
    checked = []
    missing = object()
    for row in report["observations"]:
        record = evidence.get(row["evidence"], {})
        key = row["field"]
        observed = record.get("metric_values", {}).get(key[14:], missing) if key.startswith("metric_values.") else record.get(key, missing)
        checked.append(type(observed) is type(row["value"]) and observed == row["value"])
    cited = [all(value in evidence and evidence[value]["outcome"] == "ok" for value in row["supporting_evidence"])
             for row in report["hypotheses"]]
    return {"scorable": True, "target_matches": report["target"] == target, "observations_correct": sum(checked),
            "observations_total": len(checked), "hypotheses_with_available_evidence": sum(cited),
            "hypotheses_total": len(cited), "claims": report}
