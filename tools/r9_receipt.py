"""Cross-check a finished supervisor receipt and reconstruct resource and timing statistics."""
import argparse
import json
from pathlib import Path

from tools.r9_validate import lines, verify
from tools.s11_semantic_acceptance import check, decode


def receipt(directory, candidate, formal=False):
    def load(name):
        return decode((directory / name).read_bytes())

    frozen, terminal, exit_info = (load(name) for name in ("frozen.json", "terminal.json", "exit.json"))
    check(frozen["nonce"] == exit_info["nonce"] and exit_info["experiment"] == exit_info["validation"] == 0 and
          exit_info["closed"]["mono_ns"] >= terminal["stopped"]["mono_ns"], "unconfirmed supervisor exit")
    check(exit_info["state"] == ("verified" if frozen["seconds"] == 14400 else "probe_verified"), "scope mismatch")
    check(not formal or frozen["seconds"] == 14400, "short probe cannot establish continuous formal coverage")
    result = verify(directory, candidate)
    check(result == load("validation.log"), "independent replay disagrees with supervisor validation")
    counts = {"max_offer_lag_us": 0, "peak_allocated_bytes": 0, "checkpoints": 0}
    for sample, _ in lines(directory / "timeline.jsonl"):
        counts["checkpoints"] += 1
        counts["peak_allocated_bytes"] = max(counts["peak_allocated_bytes"], sample["footprint"]["allocated"])
    for (case, _), (wire, _) in zip(lines(directory / "plan.jsonl"), lines(directory / "responses.jsonl"), strict=True):
        if case["kind"] == "enroll":
            continue
        lag = wire["start_ns"] - terminal["start"]["mono_ns"] - case["offset_ns"]
        counts["max_offer_lag_us"] = max(counts["max_offer_lag_us"], lag // 1000)
    initial = load("setup.json")["initial"]
    cycles = frozen["seconds"] // 3
    for server, per_cycle in (("documents", 2), ("operations", 4)):
        key = 'mcpguard_upstream_slot_acquisitions_total{server="' + server + '"}'
        counts[server + "_acquisitions"] = terminal["final"][key] - initial[key]
        check(counts[server + "_acquisitions"] == per_cycle * cycles, "route acquisitions")
    return {"state": exit_info["state"], "nonce": frozen["nonce"], "boot": frozen["boot"],
            "elapsed_ns": terminal["end"]["mono_ns"] - terminal["start"]["mono_ns"],
            "observed": result["observed"], **counts}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("--gateway-sha256", required=True)
    cli.add_argument("--require-formal", action="store_true")
    args = cli.parse_args()
    print(json.dumps(receipt(args.directory, args.gateway_sha256, args.require_formal), indent=2))
