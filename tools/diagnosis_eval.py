"""Compare blind inference output with a separate answer file."""
import argparse
import json
from pathlib import Path
from statistics import median


def evaluate(predictions, truth, *, coverage=False):
    predicted = {item["case"]: item for item in predictions}
    expected = {item["case"]: item for item in truth}
    if len(predicted) != len(predictions) or len(expected) != len(truth) or predicted.keys() != expected.keys():
        raise ValueError("Expected one prediction for each labelled case")
    cases = [(predicted[key], item) for key, item in expected.items()]
    faults = [(guess, label) for guess, label in cases if label["type"] != "healthy"]
    healthy = [(guess, label) for guess, label in cases if label["type"] == "healthy"]

    def ratio(count, size):
        return count / size if size else None

    result = {"cases": len(cases), "fault_cases": len(faults),
            "top1_location_accuracy": ratio(sum(guess["location"] == label["location"] for guess, label in faults), len(faults)),
            "type_accuracy": ratio(sum(guess["type"] == label["type"] for guess, label in faults), len(faults)),
            "misdiagnosis_rate": ratio(sum(guess["type"] != "unknown" and (
                guess["type"] != label["type"] or guess["location"] != label["location"])
                for guess, label in faults), len(faults)),
            "unlocalized_rate": ratio(sum(guess["location"] == "unknown" for guess, _ in faults), len(faults)),
            "false_positive_rate": ratio(sum(guess["type"] not in ("healthy", "unknown") for guess, _ in healthy), len(healthy)),
            "median_diagnostic_us": median(guess["diagnostic_us"] for guess, _ in cases) if cases else None}
    if coverage:
        localized = [(guess, label) for guess, label in faults if guess["location"] != "unknown"]
        result.update({"fault_coverage": ratio(len(localized), len(faults)),
                       "overall_abstention_rate": ratio(sum(guess["type"] == "unknown" for guess, _ in cases), len(cases)),
                       "healthy_abstention_rate": ratio(sum(guess["type"] == "unknown" for guess, _ in healthy), len(healthy)),
                       "healthy_classification_rate": ratio(sum(guess["type"] == "healthy" for guess, _ in healthy), len(healthy)),
                       "location_accuracy_when_localized": ratio(sum(guess["location"] == label["location"]
                           for guess, label in localized), len(localized)),
                       "joint_accuracy_when_localized": ratio(sum(guess["location"] == label["location"] and
                           guess["type"] == label["type"] for guess, label in localized), len(localized))})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("truth", type=Path)
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument("--joint", action="store_true")
    args = parser.parse_args()
    predictions, truth = (json.loads(path.read_text(encoding="utf-8")) for path in (args.predictions, args.truth))
    result = evaluate_joint(predictions, truth) if args.joint else evaluate(predictions, truth, coverage=args.coverage)
    print(json.dumps(result, indent=2))


def evaluate_joint(predictions, truth):
    predicted = {row["case"]: row for row in predictions}
    expected = {row["case"]: row for row in truth}
    if len(predicted) != len(predictions) or len(expected) != len(truth) or expected.keys() != predicted.keys():
        raise ValueError("Expected unique matching case identifiers")
    total = matched = offered = emitted = exact = ok_false = healthy = abstained = covered = 0
    similarities = []
    for case, label in expected.items():
        row = predicted[case]
        labels = {tuple(pair) for pair in label["labels"]}
        if "candidates" in row:
            guesses = {(item["affected_server"], item["observed_failure_type"]) for item in row["candidates"]}
            decided = row["diagnosis_status"] != "ABSTAIN"
        else:
            decided = row["type"] != "unknown"
            guesses = {(row["location"], row["type"])} if decided and row["type"] != "healthy" else set()
        intersection, union = labels & guesses, labels | guesses
        total += 1
        matched += len(intersection)
        offered += len(labels)
        emitted += len(guesses)
        exact += decided and guesses == labels
        healthy += not labels
        ok_false += not labels and bool(guesses)
        abstained += not decided
        covered += bool(labels and guesses)
        similarities.append(len(intersection) / len(union) if union else float(decided))

    def ratio(numerator, denominator):
        return numerator / denominator if denominator else None

    return {"cases": total, "fault_cases": total - healthy, "true_positive_labels": matched,
            "precision": ratio(matched, emitted), "recall": ratio(matched, offered),
            "f1": ratio(2 * matched, emitted + offered), "exact_match": ratio(exact, total),
            "jaccard": ratio(sum(similarities), total), "healthy_false_positive_rate": ratio(ok_false, healthy),
            "abstention_rate": ratio(abstained, total), "fault_coverage": ratio(covered, total - healthy),
            "median_diagnostic_us": median(row["diagnostic_us"] for row in predictions) if predictions else None}


if __name__ == "__main__":
    main()
