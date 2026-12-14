"""Pair stable pin observations and verify fail-closed behavior under a writer lock."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from statistics import median, quantiles
import sys

from tools.v2_soak import request
from tools.v2_stream_experiment import ROOT, digest, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval, multi_entry
from u3_registry import TOKEN, pins
from u3_snapshot import HeldCatalog, reset_catalog, rpc, write_version


def verify(binary, root):
    root.mkdir()
    route, database, policy = (root / name for name in ("routes.json", "pins.sqlite", "policy.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    reset_catalog()
    with documents_server(HeldCatalog) as upstream:
        write_version(route, "pins", multi_entry(upstream, max_active=8))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_SECURITY": "full",
               "MCPGUARD_BASELINES": str(database), "MCPGUARD_POLICY": str(policy), "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_PIN_HISTORY": "on"}
        with gateway_process(str(binary), env=env) as port, closing(sqlite3.connect(database, timeout=0)) as connection:
            assert rpc(port, token=TOKEN)[0] == 200
            pin = pins(database, "@registry/reader__search", 0)[1]
            approval(str(binary), database, "reader__search", pin)
            before = connection.execute("SELECT count(*) FROM tool_pin_history_v1").fetchone()[0]
            stable = [request(port, f"approved{i}") for i in range(80)]
            connection.execute("BEGIN IMMEDIATE")
            blocked = [request(port, f"writer{i}") for i in range(6)]
            connection.rollback()
            recovered = [request(port, f"recovered{i}") for i in range(6)]
            after = connection.execute("SELECT count(*) FROM tool_pin_history_v1").fetchone()[0]
    assert all(row["status"] == 200 for row in stable + recovered)
    assert all(row["status"] == 403 and row["reason"] == "baseline_unavailable" for row in blocked), blocked
    assert before == after
    rows = [{"phase": name, **row} for name, records in (("stable", stable), ("lock", blocked), ("recovered", recovered))
            for row in records]
    write_csv(root / "requests.csv", rows)
    return {"stable_median_us": median(row["elapsed_us"] for row in stable),
            "stable_p95_us": quantiles([row["elapsed_us"] for row in stable], n=20, method="inclusive")[-1],
            "stable": len(stable), "locked_denied": len(blocked), "recovered": len(recovered), "history_rows": after}


def run(binaries, target):
    target.mkdir()
    results = []
    for rotation in range(3):
        order = list(binaries) if rotation % 2 == 0 else list(reversed(binaries))
        for arm in order:
            results.append({"arm": arm, "rotation": rotation, **verify(binaries[arm], target / f"{arm}-{rotation}")})
    (target / "report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    (target / "manifest.json").write_text(json.dumps({"binaries": {name: digest(path) for name, path in binaries.items()},
        "runner_sha256": digest(Path(__file__)), "sha256": {path.relative_to(target).as_posix(): digest(path)
            for path in sorted(target.rglob("*")) if path.is_file() and path.suffix in {".json", ".csv"}}}, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run({"before": args.baseline.resolve(strict=True), "after": args.gateway.resolve(strict=True)}, args.output)))
