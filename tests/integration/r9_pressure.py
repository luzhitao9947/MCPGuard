"""New-candidate high arrival check before the long low-rate supervised run."""
from argparse import ArgumentParser, Namespace
import json
from pathlib import Path

from l1_capacity import run
from tools.r2_accounting import close
from tools.r3_paired import design
from tools.v2_stream_experiment import digest

if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--expected", required=True)
    args = parser.parse_args()
    if not __debug__ or digest(args.binary) != args.expected:
        raise ValueError("Need the frozen candidate and active assertions")
    options = design(True)["smoke"]
    options.update(gateway=args.binary, output=args.directory, policies=["adaptive-branch"], seed=409317,
                   rates=[36, 96, 144], seconds=2, phase_audit=True, checkpoint_offers=24, require_complete=False,
                   telemetry="boundary", collector="intermittent", wire_groups=8, wire_policy="critical-single",
                   wire_bytes=2048 * 1024, spool_export="async", reference_23=None)
    summary, = run(Namespace(**options), args.directory)
    directory = args.directory / "adaptive-branch"
    final = json.loads((directory / "metrics.json").read_bytes())
    report = close(final)
    all_rows = summary["all"]
    assert all_rows["sent"] == all_rows["offered"] == 552
    assert set(all_rows["client"]) == {"answered", "cancel_after_progress"}
    assert set(all_rows["http"]) <= {"200", "503"} and all_rows["http"].get("503", 0) > 0
    assert all_rows["semantic_success"] + all_rows["client"]["cancel_after_progress"] == all_rows["http_200"]
    assert all(r["semantic_success"] > 0 for r in summary["actors"].values())
    assert report["critical_generated"] and report["unknown"] > 0 and not report["partial"]
    assert final["mcpguard_proxy_request_contexts"] == final["mcpguard_pin_worker_pending"] == 0
    print(json.dumps({"outcomes":all_rows, "counts":report, "delivery":summary["delivery"]}, indent=2))
