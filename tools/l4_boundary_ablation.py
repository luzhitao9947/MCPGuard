"""Replay O7 on a fixed collector observation with and without upload evidence."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from tools.o7_spool import candidates, collector_rows


def evaluate(batches, truth):
    results = candidates(collector_rows(batches))
    exact = 0
    for row in results:
        boundaries = {(item["server"], item["boundary"]) for item in row["candidates"] if item["evidence"] == "observed"}
        label = truth[row["trace_id"]]
        correct = row["status"] == "HEALTHY" if label == "healthy" else boundaries == {("documents", label)}
        exact += correct
    return {"groups": len(batches), "exact": exact, "abstained_or_missing": len(truth) -
            sum(row["status"] != "ABSTAIN" for row in results)}


def prefix(batches, sizes, budget):
    spent = 0
    for count, size in enumerate(sizes):
        if spent + size > budget:
            return batches[:count]
        spent += size
    return batches


def analyze(directory):
    manifest = json.loads((directory / "manifest.json").read_text())

    def read(name):
        raw = (directory / name).read_bytes()
        if sha256(raw).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"Changed input artifact: {name}")
        return json.loads(raw)

    plan = read("plan.json")
    truth = read("truth.json")
    if set(plan["ordered_ids"]) != truth.keys():
        raise ValueError("Truth and plan identify different requests")
    arms = {}
    for profile in ("diagnostic", "boundary"):
        batches = read(profile + "/collector.json")
        sizes = read(profile + "/wire-bytes.json")
        if len(batches) != len(sizes) or [row["spans"][-1]["traceId"] for row in batches] != plan["ordered_ids"]:
            raise ValueError("Collector order differs from plan")
        arms[profile] = prefix(batches, sizes, plan["body_budget"])
    # Fix membership at the smaller prefix before suppressing the evidence field.
    common = min(map(len, arms.values()))
    trimmed = deepcopy(arms["boundary"])
    for batch in trimmed:
        for span in batch["spans"]:
            if "attributes" in span:
                span["attributes"] = [item for item in span["attributes"] if item["key"] != "mcp.transport.uploaded_bytes"]
    arms["boundary_without_upload"] = trimmed
    return {"binary_sha256": manifest["gateway_sha256"], "budget_bytes": plan["body_budget"],
            "common_prefix": {name: evaluate(data[:common], truth) for name, data in arms.items()},
            "original_budget_membership": {name: evaluate(data, truth) for name, data in arms.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(analyze(parser.parse_args().directory), indent=2))
