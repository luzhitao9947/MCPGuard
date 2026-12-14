"""Single WSL loopback acquisition for R5 validation, separate from every sampler."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
from random import Random
import socket
from statistics import quantiles
import sys
from time import monotonic_ns, sleep
from uuid import uuid4

from tools.v2_stream_experiment import digest, process_sample

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/integration"))
from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from l4_metered import LocalPeer, STATUS, hop
from m4 import env_for
from s2_principals import write
from u3_registry import TOKEN, entry, publish
from u9_telemetry_backoff import metrics


def sched_runtime(pid):
    return sum(int(task.read_text().split()[0]) for task in Path(f"/proc/{pid}/task").glob("*/schedstat"))


def capture(binary, out, protocol=None, spec=None):
    if protocol is None:
        protocol = ROOT / "results/r5-validation-design-20261214/protocol.json"
        assert digest(protocol) == "b57e5a46c60de9ebe75c41ae23c57dfc2cfefc90400ced23465680ab1eaa6605"
        spec = json.loads(protocol.read_text())
    assert digest(binary) == spec["gateway_sha256"]
    rng = Random(spec["seed"])
    labels = spec["labels"] * spec["repeats"]
    rng.shuffle(labels)
    aliases = list("abc")
    rng.shuffle(aliases)
    healthy, worker, closed = aliases
    warm = [uuid4().hex for _ in range(spec["warmup"])]
    cases = {uuid4().hex: label for label in labels}
    LocalPeer.cases = {**cases, **dict.fromkeys(warm, "healthy")}
    truth = {trace: ([] if case in ("healthy", "slow") else [(worker, "upstream_http"), (closed, "connect_failure")]
             if case == "compound" else [({"authentication_denied": "gateway",
             "connect_failure": closed}.get(case, worker), case)]) for trace, case in cases.items()}
    audit, routes = out / "source.jsonl", out / "routes.json"
    write(out / "truth.json", {"labels": truth, "cases": cases})
    with ExitStack() as stack:
        observer = hop(stack)
        peer = stack.enter_context(documents_server(LocalPeer))
        normal = stack.enter_context(documents_server())
        absent = stack.enter_context(socket.socket())
        absent.bind(("127.0.0.1", 0))
        publish(routes, entry(healthy, normal), entry(worker, peer), entry(closed, absent.getsockname()[1]))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_METRICS": "on",
               "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_OTLP_PORT": str(observer.server_port),
               "MCPGUARD_TRACE_LOG": str(audit), "MCPGUARD_OTLP_RETENTION": "unfiltered"}
        port, pid = stack.enter_context(gateway_process(str(binary), env=env, include_pid=True))

        def call(trace):
            label = LocalPeer.cases[trace]
            token = "r5-local-rejected" if label == "authentication_denied" else TOKEN
            name = closed if label == "connect_failure" else worker
            rpc = message("tools/list", trace) if label == "compound" else message(
                "tools/call", trace, name=name + "__search", arguments={"query": "r5-local-query"})
            start = monotonic_ns()
            status, body = exchange(port, rpc, {"Authorization": "Bearer " + token,
                                              "traceparent": f"00-{trace}-1234567890abcdef-01"})
            elapsed = monotonic_ns() - start
            assert status == STATUS[label], (label, status)
            if status == 200:
                assert body["id"] == trace
                if label == "compound":
                    assert [t["name"] for t in body["result"]["tools"]] == [healthy + "__search"]
                else:
                    assert bool(body["result"].get("isError")) == (label == "tool_error")
            return {"trace": trace, "http": status, "start_ns": start, "elapsed_ns": elapsed}

        def drain(count):
            s = metrics(port)
            return s if s["mcpguard_telemetry_export_spans_delivered_total"] == count and not any(
                s[k] for k in ("mcpguard_telemetry_queue_depth", "mcpguard_proxy_request_contexts")) else None

        for trace in warm:
            call(trace)
        wait(lambda: drain(4 * len(warm)))
        begin = sched_runtime(pid)
        clients = []
        ids, parallel = list(cases), spec["parallel"]
        with ThreadPoolExecutor(parallel) as pool:
            for index in range(0, len(ids), parallel):
                clients.extend(pool.map(call, ids[index:index + parallel]))
                sleep(.04)
        counts = {trace: {"compound": 6, "authentication_denied": 2}.get(label, 4)
                  for trace, label in LocalPeer.cases.items()}
        try:
            final = wait(lambda: drain(sum(counts.values())))
        finally:
            write(out / "terminal.json", metrics(port))
            write(out / "capture.json", observer.batches)
            write(out / "clients.json", clients)
        cpu = sched_runtime(pid) - begin
        usage = process_sample(pid)
    spans = [s for b in observer.batches for s in b["spans"]]
    logs = [json.loads(row) for row in audit.read_bytes().splitlines()]
    assert Counter(s["traceId"] for s in spans) == counts
    assert len({(s["traceId"], s["spanId"]) for s in spans}) == len(spans)
    assert sorted((s["traceId"], s["spanId"]) for s in spans) == sorted((s["trace_id"], s["span_id"]) for s in logs)
    assert not any(secret in json.dumps([spans, logs]) for secret in (TOKEN, "r5-local-rejected", "r5-local-query"))
    assert cpu > 0 and len(clients) == len(cases)
    result = {"warm": warm, "gateway_cpu_ns": cpu, "gateway_peak_rss_kib": usage["peak_rss_kib"],
              "gateway_reactor_lag_peak_us": final["mcpguard_reactor_timer_lag_peak_us"],
              "business_p99_ns": quantiles([c["elapsed_ns"] for c in clients], n=100, method="inclusive")[98],
              "capture_body_bytes_with_warmup": observer.size, "capture_audit_bytes_with_warmup": audit.stat().st_size,
              "capture_spans": len(spans), "measured_spans": len(spans) - 4 * len(warm),
              "gateway_sha256": digest(binary), "design_sha256": digest(protocol),
              "capture_runner_sha256": digest(Path(__file__)),
              "sha256": {p.name: digest(p) for p in out.iterdir() if p.is_file()}}
    write(out / "manifest.json", result)
    print(json.dumps(result))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions required")
    args.output.mkdir()
    capture(args.gateway.resolve(strict=True), args.output.resolve())
