"""Score the frozen U6 diagnosis on independent application and transport locations."""
import argparse
import json
from pathlib import Path
import random
import subprocess
import sys
import time
import uuid

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_fault_snapshot import write
from u3_multitool import MultiDocuments, reset
from u3_registry import TOKEN
from u3_snapshot import rpc
from u6_diagnosis import ROOT, selected_spans
from tools.diagnosis_eval import evaluate
from tools.v2_archive import sha


CASES = {
    "healthy": (200, 1, "none"),
    "pre_request": (503, 0, "gateway"),
    "upstream_connect": (503, 0, "gateway"),
    "response_headers": (503, 1, "gateway"),
}


def record(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def collect(binary, output, seed):
    observations, truth = [], []
    planned = random.Random(seed)
    for rotation in range(3):
        scenario = list(CASES)
        planned.shuffle(scenario)
        case_ids = [uuid.uuid5(uuid.NAMESPACE_OID, f"{seed}/{rotation}/{index}").hex
                    for index in range(len(scenario))]
        root = output / f"rotation-{rotation + 1}"
        root.mkdir()
        config, trace = root / "route.json", root / "gateway.jsonl"
        rules = [{"id": f"trial-{index}", "requestId": case_id, "direction": "request",
                  "injectionPoint": kind, "action": "http", "value": 503}
                 for index, (kind, case_id) in enumerate(zip(scenario, case_ids)) if kind != "healthy"]
        env = {**env_for("", "on"), "MCPGUARD_ROUTE_CONFIG": str(config),
               "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_TOKEN": TOKEN}
        env.pop("MCPGUARD_FAULT_CONFIG")
        reset()
        raw = []
        with documents_server(MultiDocuments) as upstream:
            write(config, upstream, "holdout", "stages", rules)
            with gateway_process(binary, env=env) as port:
                for kind, case_id in zip(scenario, case_ids):
                    before = len(MultiDocuments.business)
                    started = time.monotonic_ns()
                    status, _, _ = rpc(port, "tools/call", case_id, TOKEN, case_id)
                    elapsed = (time.monotonic_ns() - started) / 1e6
                    arrivals = len(MultiDocuments.business) - before
                    expected_status, expected_arrivals, location = CASES[kind]
                    assert (status, arrivals) == (expected_status, expected_arrivals), (kind, status, arrivals)
                    raw.append({"case": case_id, "status": status, "elapsed_ms": elapsed, "arrivals": arrivals})
                    truth.append({"case": case_id, "type": kind, "location": location})
        record(root / "http.json", raw)
        observations.extend({"case": row["case"], "http": {"status": row["status"], "elapsed_ms": row["elapsed_ms"]},
                             "trace": selected_spans(trace, row["case"])} for row in raw)
    return observations, truth


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=72453)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir()
    classifier = ROOT / "tools" / "fault_diagnosis.py"
    observed, truth = collect(str(args.gateway.resolve()), output, args.seed)
    observed_file = output / "observed.json"
    record(observed_file, observed)
    reports = {}
    for level in ("O1", "O2", "O3"):
        command = [sys.executable, "-B", str(classifier), str(observed_file), "--level", level]
        predictions = json.loads(subprocess.check_output(command, cwd=ROOT, text=True, timeout=5))
        record(output / f"predictions-{level}.json", predictions)
        reports[level] = evaluate(predictions, truth)
    record(output / "truth.json", truth)
    record(output / "report.json", reports)
    record(output / "manifest.json", {"seed": args.seed, "rotations": 3, "classifier_sha256": sha(classifier),
            "gateway_sha256": sha(args.gateway), "runner_sha256": sha(Path(__file__)),
            "sha256": {path.relative_to(output).as_posix(): sha(path) for path in sorted(output.rglob("*"))
                       if path.is_file()}})
    print(json.dumps(reports))


if __name__ == "__main__":
    main()
