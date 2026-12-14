"""Compute route demand and observed slot use from completed local windows, without replay."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from math import isclose
from pathlib import Path


def artifact(directory, manifest, name):
    data = (directory / name).read_bytes()
    if sha256(data).hexdigest() != manifest["sha256"][name]:
        raise ValueError(f"Input digest mismatch for {directory.name}/{name}")
    return json.loads(data)


def historical(directory, manifest, freeze):
    report = artifact(directory, manifest, "report.json")
    design = artifact(directory, manifest, "experiment.json")
    settings = design["settings"]
    seconds, rate = design["duration_seconds"], design["rate"]
    mix = Counter(design["mix"])
    metrics, outcomes = report["gateway_metrics"], report["counts"]
    hashes = {name: digest for digest, name in (line.split("  ", 1) for line in
              (freeze / "source.sha256").read_text().splitlines())}
    if (hashes["tests/integration/s11_saturation.py"] != design["runner_sha256"] or
            hashes["tests/integration/s4_open_loop.py"] != "882f74c53dd691d2ce561c5b149ee4ce40e08957399736140a891c90497e444f" or
            hashes["tools/v2_stream_soak.py"] != "eff17ac24bb60b40f63a4ef3a7cd3744b9a1890bd3ebf70bb8a6c6666a0552cd"):
        raise ValueError("Archived fixture timing assumptions need rechecking")
    if (report["terminal"] != "completed" or seconds * rate != sum(outcomes.values()) or
            settings["MCPGUARD_SECURITY"] != "off" or settings["MCPGUARD_FAULTS"] != "off"):
        raise ValueError("Expected a completed SECURITY_OFF, FAULTS_OFF observation")
    # Nominal fixture waits only. Preflight, catalogue service and transport have nonnegative extra cost.
    doc_delay_s = .080 * mix["slow"] / mix.total()
    ops_delay_s = (.004 * mix["fast"] + .100 * mix["stream"]) / mix.total()
    doc_slots, ops_slots = (int(settings[f"MCPGUARD_{name}_ACTIVE"]) for name in ("DOCUMENTS", "OPERATIONS"))
    successes = sum(value for key, value in outcomes.items() if key.endswith(":200"))
    misses = sum(value for key, value in outcomes.items() if key.endswith("_miss"))
    rejections = {reason: metrics[f'mcpguard_response_reason_total{{reason="gateway_queue_{reason}"}}']
                  for reason in ("full", "timeout")}
    if (successes + misses + sum(rejections.values()) != rate * seconds or
            metrics["mcpguard_proxy_offered_total"] + misses != rate * seconds):
        raise ValueError("Unaccounted historical request outcomes")
    return {"binary_sha256": design["gateway_sha256"], "seconds": seconds, "rate": rate,
            "http_200_per_s": successes / seconds, "client_misses": misses, "queue_rejections": rejections,
            "nominal_slots_for_all_offers": {"documents": rate * doc_delay_s, "operations": rate * ops_delay_s},
            "route_capacity": {"documents": doc_slots, "operations": ops_slots},
            "optimistic_all_success_fixed_mix_per_s": min(doc_slots / doc_delay_s, ops_slots / ops_delay_s),
            "observed_slow_200_per_s": outcomes["slow:200"] / seconds,
            "slow_200_nominal_share_of_documents_slot_time": outcomes["slow:200"] * .080 / (seconds * doc_slots),
            "observed_mean_queue_wait_ms": metrics["mcpguard_queue_duration_us_sum"] / metrics["mcpguard_queue_duration_us_count"] / 1000,
            "queue_time_per_nominal_second": metrics["mcpguard_queue_duration_us_sum"] / (seconds * 1e6),
            "queue_max": int(settings["MCPGUARD_MAX_QUEUE"]), "queue_peak": metrics["mcpguard_proxy_queued_peak"]}


def measured(directory, manifest):
    plan = artifact(directory, manifest, "plan.json")
    design = artifact(directory, manifest, "design.json")
    if manifest["sha256"]["plan.json"] != design["plan_sha256"]:
        raise ValueError("Plan identity mismatch")
    profiles = {}
    for policy in design["policies"]:
        summary = artifact(directory, manifest, f"{policy}/summary.json")
        rows = artifact(directory, manifest, f"{policy}/requests.json")
        dispatches = artifact(directory, manifest, f"{policy}/dispatch.json")
        if [(item["id"], item["kind"]) for item in plan] != [(item["id"], item["kind"]) for item in rows]:
            raise ValueError("Offered requests differ from the plan")
        routes = {}
        for route, data in summary["slots"].items():
            calls = [item for item in dispatches if item["server"] == route]
            visits = {call["id"] for call in calls}
            busy = data["occupied_ns"] / (data["capacity"] * summary["slot_observation_ns"])
            if not isclose(busy, data["busy_fraction"]) or not 0 <= busy <= 1 or len(visits) != data["acquisitions"]:
                raise ValueError(f"Unreconciled slot observations on {route}")
            routes[route] = {"busy_fraction": busy, "acquisitions": len(visits), "upstream_dispatches": len(calls),
                "catalog_branches": sum(plan[item]["kind"] == "catalog" for item in visits),
                "preflights": sum(call["method"] == "tools/list" and plan[call["id"]]["kind"] != "catalog" for call in calls),
                "mean_slot_ms_per_acquisition": data["occupied_ns"] / len(visits) / 1e6 if visits else None,
                "slot_ms_per_offer": data["occupied_ns"] / len(plan) / 1e6}
        profiles[policy] = {"routes": routes, "slot_observation_s": summary["slot_observation_ns"] / 1e9,
                            "sent": summary["all"]["sent"], "http_200": summary["all"]["http_200"],
                            "semantic_success": summary["all"]["semantic_success"],
                            "after_progress_cancellations": summary["all"]["client"].get("cancel_after_progress", 0)}
    return {"binary_sha256": design["gateway_sha256"], "plan_sha256": design["plan_sha256"], "profiles": profiles}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path(__file__).resolve().parents[1] / "results")
    args = parser.parse_args()
    inputs = {"30m": "v23-s11-30m-20261212-r2", "60m": "v23-s11-stream-60m-20261212",
              "slots": "l1-slots-Release-20261213", "scoped": "l1-scoped-wiring-20261213-r2/Release",
              "barrier": "l2-same-work-20261213"}
    freezes = {"30m": "v23-s11-freeze-20261212", "60m": "v23-s11-stream-freeze-20261212"}
    results = {}
    for name, source in inputs.items():
        directory = args.results / source
        raw = (directory / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        if name in freezes:
            row = historical(directory, manifest, args.results / freezes[name])
        elif name == "barrier":
            row = artifact(directory, manifest, "report.json")
            row["binary_sha256"] = manifest["gateway_sha256"]
        else:
            row = measured(directory, manifest)
        results[name] = {"input": source, "manifest_sha256": sha256(raw).hexdigest(), **row}
    print(json.dumps(results, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
