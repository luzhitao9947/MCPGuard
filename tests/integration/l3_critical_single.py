"""Compare critical-group isolation on the archived, byte-identical replay cohort."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile

from m1 import documents_server
from h2_telemetry_retention import Peer
from l3_wire_boundary import Boundary, measure, write
from m4 import env_for
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import start_collector


def verify(binary, evidence, output, native):
    manifest = json.loads((evidence / "manifest.json").read_text())
    for name in ("cohort.json", "seed.sqlite"):
        assert digest(evidence / name) == manifest["sha256"][name]
    seed = evidence / "seed.sqlite"
    cohort = json.loads((evidence / "cohort.json").read_text())
    results = {}
    with ExitStack() as stack:
        docs = stack.enter_context(documents_server(Peer))
        collector = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Boundary, bind_and_activate=False))
        collector.server_bind()
        start_collector(collector, stack)
        settings = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
                    "MCPGUARD_OTLP_PORT": str(collector.server_port), "MCPGUARD_OTLP_SPOOL_ROWS": "128",
                    "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "512", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "2048"}
        arms = ["single", "critical-single", "fixed"]
        for refuse in (0, 2):
            for pair, order in enumerate((arms, list(reversed(arms))), 1):
                trial = {}
                for arm in order:
                    env = {**settings, "MCPGUARD_OTLP_SPOOL_WIRE_POLICY": "critical-single" if arm == "critical-single" else "fixed"}
                    path = output / f"{refuse}-{pair}-{arm}"
                    trial[arm] = measure(binary, docs, collector, env, native, path, seed, cohort,
                                         1 if arm == "single" else 8, refuse)
                    if arm == "critical-single":
                        for receipt in collector.receipts:
                            groups = {item[0] for item in receipt["members"]}
                            assert len(groups) == 1 or all(not cohort[key]["important"] for key in groups)
                results[f"refuse-{refuse}-pair-{pair}"] = trial
    supported = all(row["critical-single"]["confirmed_critical_spans"] >= row["single"]["confirmed_critical_spans"]
                    and row["critical-single"]["attempts"] <= .75 * row["single"]["attempts"]
                    for row in results.values())
    write(output / "report.json", {"criterion_met": supported, "measurements": results})
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "cohort_sha256": digest(evidence / "cohort.json"),
        "seed_sha256": digest(seed), "measurement_sha256": digest(Path(__file__).with_name("l3_wire_boundary.py")),
        "sha256": {item.relative_to(output).as_posix(): digest(item) for item in sorted(output.rglob("*")) if item.is_file()}})
    print(json.dumps({"criterion_met": supported, "first_refusal_pair": results["refuse-2-pair-1"]}))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("evidence", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    if {item.name for item in args.output.iterdir()} != {"design.md"}:
        cli.error("Output must contain only the predeclared design")
    with tempfile.TemporaryDirectory(prefix="l3-replay-") as scratch:
        verify(args.gateway.resolve(strict=True), args.evidence, args.output, Path(scratch))
