"""Compare remote evidence at fixed group and body budgets on a local development set."""
import argparse
from collections import Counter
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from random import Random
import socket
import tempfile
from time import monotonic_ns
from uuid import uuid4

from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import write
from s8_diagnostic_spool import MeteredReceiver
from servers.documents import DocumentsHandler
from tools.o7_spool import candidates, collector_rows
from tools.v2_soak import resource_sample
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


SEED = 517902
BUDGET = 24576


class Peer(DocumentsHandler):
    def dispatch(self, incoming):
        identity = incoming["id"]
        kind = self.cases[identity]
        if kind == "response_missing":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_WR)
        elif kind == "upstream_http":
            self.reply(identity, status=503, error={"code": -32001, "message": "fixture busy"})
        else:
            self.reply(identity, result={"content": [], "isError": kind == "tool_error"})


def score(predictions, truth):
    by_id = {row["trace_id"]: row for row in predictions}
    assert len(by_id) == len(predictions) and by_id.keys() <= truth.keys()
    exact = alarm = abstain = 0
    correct_by_kind = Counter()
    for identity, expected in truth.items():
        result = by_id.get(identity)
        if not result or result["status"] == "ABSTAIN":
            abstain += 1
            continue
        found = {(entry["server"], entry["boundary"]) for entry in result["candidates"] if entry["evidence"] == "observed"}
        if expected == "healthy":
            alarm += bool(found)
            correct = result["status"] == "HEALTHY"
        else:
            correct = found == {("documents", expected)}
        exact += correct
        correct_by_kind[expected] += correct
    return {"cases": len(truth), "exact": exact, "abstentions": abstain, "healthy_false_alarms": alarm,
            "exact_by_class": dict(correct_by_kind)}


def diagnoses(batches, sizes, limit):
    consumed = 0
    accepted = []
    for group, size in zip(batches, sizes, strict=True):
        if limit is not None and consumed + size > limit:
            break
        consumed += size
        accepted.append(group)
    begin = monotonic_ns()
    predictions = candidates(collector_rows(accepted))
    return predictions, {"otlp_body_bytes": consumed, "groups": len(accepted),
                         "diagnosis_ns": monotonic_ns() - begin}


def run(binary, output, database, upstream, identities, profile):
    output.mkdir()
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), MeteredReceiver, bind_and_activate=False))
        receiver.server_bind()
        receiver.available, receiver.batches, receiver.wire_bytes = True, [], []
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_SPOOL_PROFILE": profile,
               "MCPGUARD_OTLP_SPOOL": str(database), "MCPGUARD_OTLP_SPOOL_ROWS": "16",
               "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "256", "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "64",
               "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "1"}
        sessions = []
        with gateway_process(str(binary), upstream, env=env, include_pid=True) as (port, pid):
            before = resource_sample(pid)
            for identity in identities:
                start = monotonic_ns()
                status, _ = exchange(port, message("tools/call", identity, name="documents__search", arguments={"query": "private-query"}),
                                     {"Authorization": "Bearer " + TOKEN, "traceparent": f"00-{identity}-1234567890abcdef-01"})
                sessions.append({"id": identity, "http": status, "elapsed_ns": monotonic_ns() - start})
                wait(lambda: len(receiver.batches) == len(sessions))
            end = wait(lambda: (snapshot if (snapshot := metrics(port))["mcpguard_telemetry_spool_pending"] == 0 and
                        snapshot["mcpguard_telemetry_export_spans_delivered_total"] == 4 * len(identities) else None))
            after = resource_sample(pid)
    batches, sizes = receiver.batches, receiver.wire_bytes
    assert [batch["spans"][-1]["traceId"] for batch in batches] == identities
    spans = [span for batch in batches for span in batch["spans"]]
    assert len(spans) == 4 * len(identities) == len({(span["traceId"], span["spanId"]) for span in spans})
    assert all(len(json.dumps(span, separators=(",", ":")).encode()) <= 1024 for span in spans)
    assert not any(private in json.dumps(spans) for private in ("private-query", TOKEN, "fault.rule_id", "fault.injected"))
    assert sum(sizes) == end["mcpguard_telemetry_spool_export_body_bytes_total"]
    write(output / "sessions.json", sessions)
    write(output / "metrics.json", end)
    write(output / "collector.json", batches)
    write(output / "wire-bytes.json", sizes)
    measurements = {"spans": len(spans), "rss_peak_kib": after["peak_rss_kib"],
                    "cpu_ticks": after["cpu_ticks"] - before["cpu_ticks"],
                    "spool_peak_bytes": end["mcpguard_telemetry_spool_disk_peak_bytes"],
                    "spool_payload_bytes": end["mcpguard_telemetry_spool_buffered_bytes_total"]}
    for arm, budget in (("all", None), ("budget", BUDGET)):
        predictions, measurements[arm] = diagnoses(batches, sizes, budget)
        write(output / (arm + "-predictions.json"), predictions)
    return measurements


def verify(binary, output, root):
    labels = ["healthy", "upstream_http", "response_missing", "tool_error"] * 6
    Random(SEED).shuffle(labels)
    ids = [uuid4().hex for _ in labels]
    Peer.cases = dict(zip(ids, labels, strict=True))
    write(output / "plan.json", {"ordered_ids": ids, "seed": SEED, "body_budget": BUDGET})
    with documents_server(Peer) as upstream:
        results = {profile: run(binary, output / profile, root / (profile + ".sqlite"), upstream, ids, profile)
                   for profile in ("diagnostic", "boundary")}
    write(output / "truth.json", Peer.cases)
    for profile, observation in results.items():
        for arm in ("all", "budget"):
            predictions = json.loads((output / profile / (arm + "-predictions.json")).read_text())
            observation[arm].update(score(predictions, Peer.cases))
    write(output / "report.json", results)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "o7_sha256": digest(Path(__file__).parents[2] / "tools/o7_spool.py"),
        "sha256": {item.relative_to(output).as_posix(): digest(item) for item in output.rglob("*") if item.is_file()}})
    print(json.dumps(results))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory(prefix="l4-boundary-") as native:
        root = Path(native)
        output = args.output or root / "results"
        output.mkdir()
        verify(args.gateway.resolve(strict=True), output, root)
