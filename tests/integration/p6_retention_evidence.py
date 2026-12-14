"""Score diagnosis from confirmed OTLP rows, with and without the trusted audit join."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import subprocess
import sys

from m1 import documents_server as _repository_imports
from tools.diagnosis_eval import evaluate_joint
from tools.trace_report import lifecycle_projection, read_rows
from tools.v2_stream_experiment import digest


def save(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")


def projection(span):
    attributes = {}
    for field in span.get("attributes", []):
        value = field["value"]
        if "intValue" in value:
            attributes[field["key"]] = int(value["intValue"])
        elif "boolValue" in value:
            attributes[field["key"]] = value["boolValue"]
        elif "stringValue" in value:
            attributes[field["key"]] = value["stringValue"]
    return {"trace_id": span["traceId"], "span_id": span["spanId"], "parent_span_id": span.get("parentSpanId"),
            "event": span["name"], "failed": span.get("status", {}).get("code") == 2, "attributes": attributes}


def verify(original, output):
    output.mkdir()
    manifest = json.loads((original / "manifest.json").read_text(encoding="utf-8"))
    for relative, expected in manifest["sha256"].items():
        assert digest(original / relative) == expected, relative
    result = defaultdict(dict)
    for window in sorted(original.glob("[01]-*")):
        samples = json.loads((window / "requests.json").read_text(encoding="utf-8"))
        captures = json.loads((window / "collector.json").read_text(encoding="utf-8"))
        accepted = [projection(span) for batch in captures if batch["accepted"] for span in batch["spans"]]
        accepted_ids = {(span["trace_id"], span["span_id"]) for span in accepted}
        joined = [span for span in read_rows([window / "gateway.jsonl"])
                  if (span["trace_id"], span["span_id"]) in accepted_ids]
        cases = [{"case": sample["id"], "http": {"responses": [
            {"status": sample["status"], "operation": "documents__search"}]}} for sample in samples]
        truth = [{"case": sample["id"], "labels": [["documents", "upstream_http"]] if sample["status"] == 503 else []}
                 for sample in samples]
        save(output / f"{window.name}.truth.json", truth)
        for mode, rows in (("collector_only", accepted), ("confirmed_ids_and_audit", joined)):
            observed = output / f"{window.name}.{mode}.observed.json"
            save(observed, lifecycle_projection(rows, cases, retain_orphans=True))
            result_text = subprocess.check_output([sys.executable, "-B", "-m", "tools.fault_diagnosis",
                                                   str(observed), "--level", "O6"], text=True)
            predictions = json.loads(result_text)
            save(output / f"{window.name}.{mode}.predictions.json", predictions)
            result[window.name][mode] = evaluate_joint(predictions, truth)
    assert len(result) == 6
    for name, modes in result.items():
        if name.endswith("durable"):
            assert modes["collector_only"]["true_positive_labels"] == 0
            assert modes["confirmed_ids_and_audit"]["true_positive_labels"] > 0
    save(output / "report.json", result)
    save(output / "manifest.json", {"input_manifest_sha256": digest(original / "manifest.json"),
        "gateway_sha256": manifest["gateway_sha256"], "source_sha256": digest(Path(__file__)),
        "sha256": {file.name: digest(file) for file in sorted(output.iterdir()) if file.is_file()}})
    print({name: {mode: row["true_positive_labels"] for mode, row in modes.items()} for name, modes in result.items()})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("original", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    verify(args.original, args.output)
