"""Measure configuration publication and data-plane checks while each SQLite database is held."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import signal
import sqlite3
import time

from tools.v2_soak import request
from tools.v2_stream_experiment import digest, write_csv
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval, multi_entry
from u3_policy_snapshot import change
from u3_registry import TOKEN, pins
from u3_snapshot import HeldCatalog, reset_catalog, rpc, write_version
from u9_telemetry_backoff import metrics


def window(port, name, seconds, expected):
    deadline = time.monotonic() + seconds
    rows = []
    while time.monotonic() < deadline:
        row = request(port, f"{name}-{len(rows)}")
        rows.append({"phase": name, **row})
        assert (row["status"], row["config_version"], row["reason"]) == expected, row
        time.sleep(0.1)
    return rows


def run(binary, root, seconds):
    root.mkdir()
    route, candidate, runtime, fingerprints, policy = (root / name for name in
        ("initial.json", "candidate.json", "routes.sqlite", "pins.sqlite", "policy.json"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    reset_catalog()
    with documents_server(HeldCatalog) as upstream:
        write_version(route, "A", multi_entry(upstream, max_active=8))
        write_version(candidate, "B", multi_entry(upstream, max_active=6))
        environment = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_ROUTE_RELOAD": str(candidate),
            "MCPGUARD_ROUTE_STATE": str(runtime), "MCPGUARD_BASELINES": str(fingerprints), "MCPGUARD_SECURITY": "full",
            "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_POLICY": str(policy), "MCPGUARD_METRICS": "on", "MCPGUARD_PIN_HISTORY": "on"}
        with gateway_process(str(binary), env=environment, include_pid=True) as (port, pid):
            assert rpc(port, token=TOKEN)[0] == 200
            approval(str(binary), fingerprints, "reader__search", pins(fingerprints, "@registry/reader__search", 0)[1])
            rows = window(port, "normal", 0.3, (200, "A", ""))
            start = metrics(port)
            with closing(sqlite3.connect(fingerprints, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                change(port, pid, signal.SIGHUP, "published")
                rows.extend(window(port, "pins_locked", seconds, (403, "B", "baseline_unavailable")))
                writer.rollback()
            write_version(candidate, "C", multi_entry(upstream, max_active=8))
            with closing(sqlite3.connect(runtime, timeout=0)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                change(port, pid, signal.SIGHUP, "rejected")
                rows.extend(window(port, "routes_locked", seconds, (200, "B", "")))
                writer.rollback()
            change(port, pid, signal.SIGHUP, "published")
            rows.extend(window(port, "restored", 0.3, (200, "C", "")))
            end = metrics(port)
    write_csv(root / "requests.csv", rows)
    counts = {name: sum(row["phase"] == name for row in rows) for name in ("normal", "pins_locked", "routes_locked", "restored")}
    deltas = {name: value - start[name] for name, value in end.items() if "pin_worker_" in name and name.endswith("total")}
    assert deltas.get("mcpguard_pin_worker_unavailable_total") == counts["pins_locked"]
    report = {"minimum_hold_seconds_each": seconds, "requests": counts, "pin_worker_deltas": deltas,
              "route_actions": ["pins lock published B", "route lock rejected C", "lock released published C"]}
    (root / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "sha256": {p.name: digest(p) for p in sorted(root.iterdir()) if p.suffix in (".json", ".csv")}}, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--hold-seconds", type=int, choices=range(2, 61), default=8, metavar="SECONDS")
    args = cli.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output.resolve(), args.hold_seconds)))
