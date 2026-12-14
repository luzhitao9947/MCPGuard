"""Measure the additional round-trip cost of state-only MRTR on loopback."""
import argparse
import json
from pathlib import Path
import platform
import random
from statistics import median, quantiles
import time

from h4_mrtr import Continuation
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from agents.deterministic import exchange, message
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, write_csv

SEED = 929213
NAME = "docs__search"
AUTH = {"Authorization": "Bearer " + TOKEN}
SHAPES = ("once", "more")
WINDOW_SIZE = 30


class Peer(Continuation):
    catalog_visits = 0

    def dispatch(self, request):
        if request["method"] == "tools/list":
            type(self).catalog_visits += 1
        if request["method"] == "tools/call" and request["params"]["arguments"]["query"] == "once":
            self.business.append(request["id"])
            self.reply(request["id"], result={"content": [], "structuredContent": {"continued": True}})
        else:
            super().dispatch(request)


def workflow(port, shape, key):
    args = {"name": NAME, "arguments": {"query": shape}}
    now = time.monotonic_ns()
    status, reply = exchange(port, message("tools/call", key, **args), AUTH)
    assert status == 200 and reply["id"] == key, reply
    first = (time.monotonic_ns() - now) / 1e6
    if shape == "more":
        assert reply["result"]["resultType"] == "input_required", reply
        status, reply = exchange(port, message("tools/call", key + "-resume", **args,
            requestState=reply["result"]["requestState"]), AUTH)
        assert status == 200 and reply["id"] == key + "-resume", reply
    assert reply["result"]["structuredContent"] == {"continued": True}, reply
    return first, (time.monotonic_ns() - now) / 1e6


def run(binary, output):
    output.mkdir()
    routes, policy, baseline = (output / key for key in ("routes.json", "policy.json", "pins.sqlite"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    visits, windows, orders = [], [], []
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes),
           "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(baseline),
           "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_MRTR_TOOL": NAME}
    Peer.business.clear()
    Peer.received_state.clear()
    with documents_server(Peer) as upstream:
        publish(routes, entry("docs", upstream, "search"))
        with gateway_process(str(binary), env=env, include_pid=True) as (port, pid):
            assert exchange(port, message("tools/list", "enroll"), AUTH)[0] == 200
            approval(str(binary), baseline, NAME, pins(baseline, "@registry/" + NAME, 0)[1])
            for shape in SHAPES:
                workflow(port, shape, "warm-" + shape)
            randomizer = random.Random(SEED)
            for rotation in range(4):
                order = randomizer.sample(SHAPES, len(SHAPES))
                orders.append(order)
                for shape in order:
                    count_before, catalog_before = len(Peer.business), Peer.catalog_visits
                    samples = []
                    for i in range(WINDOW_SIZE):
                        first, total = workflow(port, shape, f"{rotation}-{shape}-{i}")
                        samples.append(total)
                        visits.append({"rotation": rotation, "shape": shape, "workflow": i, "initial_ms": first, "elapsed_ms": total})
                    business, catalog = len(Peer.business) - count_before, Peer.catalog_visits - catalog_before
                    assert business == catalog == WINDOW_SIZE * (1 if shape == "once" else 2)
                    resources = resource_sample(pid)
                    windows.append({"rotation": rotation, "shape": shape, "workflows": WINDOW_SIZE,
                        "business_calls": business, "catalog_preflights": catalog, "median_ms": median(samples),
                        "p95_ms": quantiles(samples, n=20, method="inclusive")[-1],
                        "end_rss_kib": resources["rss_kib"], "end_fd": resources["descriptors"]})
    write_csv(output / "requests.csv", visits)
    write_csv(output / "windows.csv", windows)
    report = {shape: [row for row in windows if row["shape"] == shape] for shape in SHAPES}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    leaves = ("routes.json", "policy.json", "requests.csv", "windows.csv", "report.json")
    (output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
        "seed": SEED, "orders": orders, "host": platform.platform(), "security": "full", "mrtr_tool": NAME,
        "mrtr_ttl_ms": 30000, "sha256": {leaf: digest(output / leaf) for leaf in leaves}}, indent=2) + "\n",
        encoding="utf-8")
    return {shape: [round(row["median_ms"], 3) for row in report[shape]] for shape in SHAPES}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", required=True, type=Path)
    args = cli.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output.resolve())))
