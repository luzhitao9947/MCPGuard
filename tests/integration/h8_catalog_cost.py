"""Measure new catalog transport arms without replaying the old 2.0 benchmark."""
import argparse
import json
from pathlib import Path
import platform
import random
from statistics import median, quantiles
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from h4_pagination import Paged, listing, names
from h5_https import certificate, tls_fixture
from u3_multitool import multi_entry
from u3_registry import publish
from tools.v2_stream_experiment import digest, write_csv


ARMS = {"http_single": (False, False), "http_three": (False, True),
        "tls_single": (True, False), "tls_three": (True, True)}
SEED = 782377


def run(binary, output):
    output.mkdir()
    authority = certificate(output, "local-ca")
    presentation = certificate(output, "local-server", "IP:127.0.0.1", authority)
    calls, windows, schedule = [], [], []
    for rotation in range(3):
        labels = list(ARMS)
        random.Random(SEED + rotation).shuffle(labels)
        schedule.append(labels)
        for label in labels:
            using_tls, paginated = ARMS[label]
            Paged.variant = "valid" if paginated else "single"
            Paged.seen.clear()
            route = output / f"route-{rotation}-{label}.json"
            listener = tls_fixture(presentation, handler=Paged) if using_tls else documents_server(Paged)
            environment = {**env_for("", "off"), "MCPGUARD_CATALOG_PAGES": "3", "MCPGUARD_ROUTE_CONFIG": str(route)}
            with listener as upstream:
                registration = multi_entry(upstream)
                if using_tls:
                    registration["https"] = True
                    environment["MCPGUARD_UPSTREAM_CA"] = str(authority[0])
                publish(route, registration)
                with gateway_process(str(binary), env=environment) as port:
                    for i in range(4):
                        assert listing(port, f"warm-{i}")[0] == 200
                    Paged.seen.clear()
                    values = []
                    for i in range(25):
                        now = time.monotonic_ns()
                        status, reply = listing(port, f"measured-{i}")
                        values.append((time.monotonic_ns() - now) / 1e6)
                        assert status == 200 and names(reply) == {"reader__summary", "reader__search"}
                    visits = len(Paged.seen)
                    assert visits == 25 * (3 if paginated else 1)
                    calls.extend({"rotation": rotation, "setting": label, "request": i, "elapsed_ms": ms}
                                 for i, ms in enumerate(values))
                    windows.append({"rotation": rotation, "setting": label, "requests": 25, "page_visits": visits,
                                    "median_ms": median(values), "p95_ms": quantiles(values, n=20, method="inclusive")[-1]})
    write_csv(output / "requests.csv", calls)
    write_csv(output / "windows.csv", windows)
    summary = {arm: [row for row in windows if row["setting"] == arm] for arm in ARMS}
    (output / "report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    files = [path for path in output.iterdir() if path.suffix in (".csv", ".json")]
    (output / "manifest.json").write_text(json.dumps({"gateway_sha256": digest(binary), "seed": SEED, "host": platform.platform(),
        "orders": schedule, "runner_sha256": digest(Path(__file__)), "sha256": {p.name: digest(p) for p in sorted(files)}}, indent=2),
        encoding="utf-8")
    return {arm: [round(row["median_ms"], 3) for row in parts] for arm, parts in summary.items()}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", required=True, type=Path)
    args = cli.parse_args()
    print(json.dumps(run(args.gateway.resolve(strict=True), args.output.resolve())))
