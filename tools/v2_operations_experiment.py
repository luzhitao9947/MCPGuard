"""Measure v2 behavior under live database, telemetry, and reload conditions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import time

from tools.v2_stream_experiment import ROOT, digest, tree_hash, write_csv

sys.path.insert(0, str(ROOT / "tests" / "integration"))
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_approval_worker import metric
from u3_multitool import approval, multi_entry
from u3_policy_snapshot import change
from u3_registry import TOKEN, pins, publish
from u3_snapshot import HeldCatalog, reset_catalog, rpc, state, wait_for, write_version


class Collector(BaseHTTPRequestHandler):
    received = 0

    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/traces" or not 0 < size <= 1_048_576:
            self.send_error(400)
            return
        body = json.loads(self.rfile.read(size))
        type(self).received += len(body.get("resourceSpans", []))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def read(port, identity, scenario, condition, repeat):
    start = time.perf_counter_ns()
    status, version, body = rpc(port, "tools/call", identity, TOKEN)
    row = {"scenario": scenario, "condition": condition, "repeat": repeat, "id": identity,
           "status": status, "version": version, "latency_ms": (time.perf_counter_ns() - start) / 1e6,
           "reason": body.get("error", {}).get("data", {}).get("reason", "")}
    return row


def burst(port, scenario, condition, repeat):
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(lambda index: read(port, f"sample{index}", scenario, condition, repeat), range(6)))


def database_stress(binary, root, upstream, repeat, rows, evidence):
    route, policy, approvals = (root / name for name in (f"db{repeat}.json", f"policy{repeat}.json", f"pins{repeat}.sqlite"))
    publish(route, multi_entry(upstream))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(route), "MCPGUARD_SECURITY": "full",
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(approvals), "MCPGUARD_TOKEN": TOKEN}
    with gateway_process(str(binary), env=env) as port:
        assert rpc(port, token=TOKEN)[0] == 200
        approval(str(binary), approvals, "reader__search", pins(approvals, "@registry/reader__search", 0)[1])
        before = burst(port, "sqlite", "available", repeat)
        with closing(sqlite3.connect(approvals, timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            locked = burst(port, "sqlite", "locked", repeat)
            lock.rollback()
        after = burst(port, "sqlite", "recovered", repeat)
    assert all(row["status"] == 200 for row in before + after)
    assert all(row["status"] == 403 and row["reason"] == "baseline_unavailable" for row in locked)
    rows.extend(before + locked + after)
    evidence[route.name], evidence[policy.name] = digest(route), digest(policy)


def telemetry_stress(binary, upstream, repeat, rows, counters):
    with documents_server(Collector) as up, closing(socket.socket()) as down:
        down.bind(("127.0.0.1", 0))
        for condition, endpoint in (("available", up), ("unavailable", down.getsockname()[1])):
            before = Collector.received
            env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN,
                   "MCPGUARD_METRICS": "on", "MCPGUARD_OTLP_PORT": str(endpoint)}
            with gateway_process(str(binary), upstream, env=env) as port:
                def visit(index):
                    start = time.perf_counter_ns()
                    from agents.deterministic import exchange, message
                    status, response = exchange(port, message("tools/call", index, name="documents__search",
                                                              arguments={"query": "fixture"}),
                                                {"Authorization": "Bearer " + TOKEN})
                    assert status == 200 and response["id"] == index
                    return {"scenario": "otlp", "condition": condition, "repeat": repeat, "id": index,
                            "status": status, "version": None, "latency_ms": (time.perf_counter_ns() - start) / 1e6,
                            "reason": ""}
                with ThreadPoolExecutor(max_workers=3) as pool:
                    rows.extend(pool.map(visit, range(6)))
                if condition == "unavailable":
                    wait_for(lambda: metric(port, "mcpguard_telemetry_export_failure_total") > 0)
                else:
                    wait_for(lambda: Collector.received > before)
                failures = metric(port, "mcpguard_telemetry_export_failure_total")
            counters.append({"repeat": repeat, "condition": condition, "export_failures": failures,
                             "received_resource_spans": Collector.received - before})


def reload_stress(binary, root, upstream, repeat, rows, evidence):
    initial, next_file, database = (root / name for name in (f"initial{repeat}.json", f"next{repeat}.json", f"route{repeat}.db"))
    write_version(initial, "A", multi_entry(upstream, max_active=2))
    write_version(next_file, "B", multi_entry(upstream, max_active=4))
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(initial),
           "MCPGUARD_ROUTE_RELOAD": str(next_file), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN}
    HeldCatalog.entered.clear()
    HeldCatalog.release.clear()
    with gateway_process(str(binary), env=env, include_pid=True) as (port, pid), ThreadPoolExecutor(1) as pool:
        old = pool.submit(read, port, "held", "reload", "old_in_flight", repeat)
        try:
            assert HeldCatalog.entered.wait(1.2)
            change(port, pid, signal.SIGHUP, "published")
            assert state(database) == ("B", "A")
            after = burst(port, "reload", "new_traffic", repeat)
        finally:
            HeldCatalog.release.set()
        previous = old.result()
    assert previous["status"] == 200 and previous["version"] == "A"
    assert all(item["status"] == 200 and item["version"] == "B" for item in after)
    rows.extend([previous, *after])
    evidence[initial.name], evidence[next_file.name] = digest(initial), digest(next_file)


def run(binary, output):
    output.mkdir()
    rows, counters, evidence = [], [], {}
    reset_catalog()
    with documents_server(HeldCatalog) as upstream:
        for repeat in range(3):
            database_stress(binary, output, upstream, repeat, rows, evidence)
            telemetry_stress(binary, upstream, repeat, rows, counters)
            reload_stress(binary, output, upstream, repeat, rows, evidence)
    write_csv(output / "operations_v2.csv", rows)
    write_csv(output / "telemetry_windows.csv", counters)
    manifest = {"binary_sha256": digest(binary), "tree_sha256": tree_hash(), "runner_sha256": digest(Path(__file__)),
                "requests": len(rows), "repeats": 3, "config_sha256": evidence,
                "data_sha256": {name: digest(output / name) for name in ("operations_v2.csv", "telemetry_windows.csv")}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output)))
