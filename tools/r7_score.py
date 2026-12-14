"""Validate the realized treatments, then score frozen predictions without a network."""
import argparse
from collections import Counter
import json
from pathlib import Path


CASES = {
    # Observed child HTTP, ground-truth reason, business dispatch, location, inferred boundary.
    "healthy":   (200, None, True, None, None),
    "business":  (200, None, True, "resource", "tool_error"),
    "http":      (503, None, True, "resource", "upstream_http"),
    "transport": (502, None, True, "transport", "response_missing"),
    "catalog":   (403, "definition_quarantined", False, "gateway", "catalog_gate"),
    "arguments": (403, "before", False, "gateway", "admission_policy"),
    "output":    (403, "after", True, "gateway", "response_policy"),
    "revoked":   (403, "tool_revoked", False, "gateway", "revoked"),
    "perimeter": (403, "local", False, "gateway", "admission_policy"),
}


def truth(observed, kind, bindings):
    status, reason, dispatched, location, cause = CASES[kind]
    edge = kind == "perimeter"
    witness = observed["outer"] if edge else observed["inner"]
    assert witness == {"http": status, "reason": reason, "is_error": kind == "business"}, (kind, witness)
    if edge:
        assert observed["inner"] is None
    else:
        assert observed["outer"] == {"http": 200, "is_error": kind != "healthy", "reason": None}
    expected = [] if kind in ("arguments", "perimeter", "revoked") else ["tools/list"]
    if dispatched:
        expected.append("tools/call")
    assert observed["requests"] == expected, (kind, observed)
    binding = bindings[0 if edge else 1]
    site = binding["identity"][0]
    gateway_denied = location == "gateway"
    return {"status": "LOCATED" if location else "HEALTHY", "failure_location": location,
            "boundary": "policy_denied" if gateway_denied else cause, "decision_gateway": site if gateway_denied else None,
            "protected_resource": [site, binding["resource"]], "inferred_cause": cause, "gateway_http": status,
            "consequence": "entry_rejected" if edge else "completed" if not location else "propagated_tool_error"}


def signature(result):
    if result["status"] != "LOCATED":
        return result["status"]
    instance, server = result["protected_resource"]
    return [(instance, "gateway" if result["failure_location"] == "gateway" else server, result["boundary"])]


def historical(rows, owners):
    proposed = [(owners.get(row["request_span"]), item["server"], item["boundary"])
                for row in rows for item in row["candidates"] if item["evidence"] == "observed"]
    if proposed:
        return proposed
    return "HEALTHY" if rows and all(row["status"] == "HEALTHY" for row in rows) else "ABSTAIN"


def score(directory):
    def read(name):
        return json.loads((directory / (name + ".json")).read_bytes())

    inputs = read("blind")
    predictions = read("predictions")
    trial = read("truth")
    assert len(inputs) == len(predictions) == len(trial["plan"])
    assert {item["trace"] for item in inputs} == set(trial["plan"])
    methods = ("o7", "decision_sites", "linked_decision_sites", "attribution")
    stats = {method: Counter(exact=0, abstain=0, false_healthy=0, incorrect=0) for method in methods}
    kinds, gaps, complete, misses = Counter(), Counter(), 0, []
    for data, output in zip(inputs, predictions, strict=True):
        trace = data["trace"]
        projection = output["attribution"]
        assert trace == projection["trace"]
        case = trial["plan"][trace]
        kinds[case["case"]] += 1
        expected = truth(trial["observed"][trace], case["case"], data["bindings"])
        owners = {row["span_id"]: gateway for gateway, channel in data["channels"].items()
                  for row in channel if row["event"] == "mcp.gateway.receive"}
        linked = [result for result in output["decision_sites"] if result["request_span"] == projection.get("linked_span")]
        guesses = {key: historical(output[key], owners) for key in ("o7", "decision_sites")}
        guesses["linked_decision_sites"] = historical(linked, owners)
        guesses["attribution"] = signature(projection)
        for method, guess in guesses.items():
            counts = stats[method]
            if guess == "ABSTAIN":
                counts["abstain"] += 1
            elif guess == signature(expected):
                counts["exact"] += 1
            else:
                counts["incorrect"] += 1
                counts["false_healthy"] += guess == "HEALTHY"
        if projection["status"] == "ABSTAIN":
            gaps[projection["gap"]] += 1
        elif all(projection.get(key) == value for key, value in expected.items()):
            complete += 1
        else:
            misses.append(trace)
    new = stats["attribution"]
    sparse = read("frozen")["window"] in ("censored", "silent")
    met = (new["abstain"] == len(inputs) if sparse else
           new["exact"] >= stats["linked_decision_sites"]["exact"] and not new["incorrect"] and not misses)
    return {"workflows": len(inputs), "by_kind": kinds, "coarse_location": stats, "all_fields_match": complete,
            "coverage": (len(inputs) - new["abstain"]) / len(inputs), "abstentions": gaps,
            "mismatched_predictions": misses, "criterion_met": met}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    print(json.dumps(score(cli.parse_args().directory), indent=2))
