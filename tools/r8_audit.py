"""Offline cross-check of the three frozen R8 phases, without loading a model or a gateway."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from r8_scoring import MODES, check, compute, lines


NAMES = {"inspect_logs": "logs__read", "inspect_metrics": "metrics__sample", "measure_connection": "diagnostics__probe"}


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def audit(inputs, destination):
    identities, protocols, traces, nodes = set(), set(), set(), set()
    reports, trials = {}, []
    for group, folder in zip(("development", "validation", "holdout"), inputs, strict=True):
        identity, manifest = read(folder / "identity.json"), read(folder / "manifest.json")
        identities.add((digest(folder / "identity.json"), manifest["gateway_sha256"]))
        protocols.add(sha256(json.dumps(manifest["inputs"], sort_keys=True).encode()).hexdigest())
        check(identity["same_user"] and not identity["elevated"] and identity["wsl_uid"] == "1001", folder)
        check(manifest["group"] == group and (folder / "exit.txt").read_text().strip() == "0", folder)
        check(all(digest(folder / p) == v for p, v in manifest["sha256"].items()), "Changed trial data")
        report = compute(folder, group)
        check(read(folder / "scores.json") == report, "Scoring mismatch")
        reports[group] = {k: v for k, v in report.items() if k not in ("blind", "workflows")}
        reports[group]["manifest_sha256"] = digest(folder / "manifest.json")
        for trial in lines(folder / "raw.jsonl"):
            node, trace = trial["node"], trial["trace"]
            check(node not in nodes and trace not in traces, "Repeated task or trace")
            nodes.add(node)
            traces.add(trace)
            calls = [s for s in trial["agent"].get("segments", []) if isinstance(s, dict) and s["type"] == "functionCall"]
            for call, action in zip(calls, trial["actions"], strict=True):
                check(call["params"] == action["params"] and NAMES[call["name"]] == action["tool"], "Model action mismatch")
                if "evidence" in action:
                    check(call["result"] == action["evidence"], "Model-visible evidence mismatch")
            for mode in MODES:
                response = trial[mode]
                assessment = report["blind"][node][mode]
                workflow = report["workflows"][node]
                trials.append(dict(group=group, node=node, trace=trace, mode=mode,
                                   tokens=response["tokens"]["usedOutputTokens"], stop=response.get("stop"),
                                   elapsed_ms=response["elapsed_ms"], **assessment, **workflow,
                                   business=assessment["exact"] and workflow["constrained_matches"]))
    check(len(protocols) == len(identities) == 1 and len(nodes) == 14, "Frozen input changed")
    destination.mkdir()
    with (destination / "trials.csv").open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=trials[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(trials)
    metadata = dict(outcomes=reports, trials_sha256=digest(destination / "trials.csv"),
                    verifier_sha256=digest(Path(__file__)), frozen_input_sha256=protocols.pop())
    (destination / "verification.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(reports["holdout"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs=3, metavar="PHASE")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    audit(args.folders, args.destination)
