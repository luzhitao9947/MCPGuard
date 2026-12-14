"""Separate collector ACKs from SQLite finalization under a real competing writer."""
import argparse
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Event

from m1 import documents_server, gateway_process
from h2_telemetry_retention import Peer, wait
from l3_async_capacity import issue
from l3_async_export import ledger, INFLIGHT, DELIVERED
from m4 import env_for
from s1_spool_ingest import HeldCollector
from tools.r2_accounting import close
from tools.spool_accounting import PREFIX
from tools.v2_stream_experiment import digest
from u3_registry import TOKEN
from u9_telemetry_backoff import metrics, start_collector


def observe(binary, upstream, database, mode, lock):
    with ExitStack() as stack:
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), HeldCollector, bind_and_activate=False))
        receiver.server_bind()
        receiver.batches, receiver.partial = [], False
        receiver.entered, receiver.release = Event(), Event()
        start_collector(receiver, stack)
        env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_OTLP_PORT": str(receiver.server_port), "MCPGUARD_OTLP_SPOOL": str(database),
               "MCPGUARD_OTLP_SPOOL_EXPORT": mode}
        with gateway_process(str(binary), upstream, env=env) as port:
            trace = issue(port, True)
            try:
                assert receiver.entered.wait(2)
                with closing(sqlite3.connect(database, timeout=.1)) as writer:
                    if lock:
                        writer.execute("BEGIN IMMEDIATE")
                    assert ledger(database)["wire"] == [(1, 1, 4, None)]
                    receiver.release.set()

                    def finished():
                        m = metrics(port)
                        if m[DELIVERED] == 4 and not m[INFLIGHT] and m[PREFIX + "fully_confirmed_spans_total"] == 4:
                            if not lock or m[PREFIX + "errors_total"]:
                                return m
                    cut = wait(finished)
                    writer.rollback()
            finally:
                receiver.release.set()
        before = ledger(database)
        assert before == ({"groups": [(1, 4, None)], "wire": [(1, 1, 4, None)]} if lock else
                          {"groups": [(2, 4, 4)], "wire": [(2, 1, 4, 4)]}), before
        assert bool(cut[PREFIX + "errors_total"]) == lock
        account = close(cut)
        assert account["critical_confirmed_range"] == [3, 3] and account["confirmed"] == 4
        with gateway_process(str(binary), upstream, env=env) as port:
            recovered = wait(lambda: m if (m := metrics(port))[PREFIX + "recovered_unknown_spans_total"] ==
                             (4 if lock else 0) else None)
        after = ledger(database)
        assert after == ({"groups": [(4, 4, None)], "wire": [(4, 1, 4, None)]} if lock else before)
        assert recovered[PREFIX + "replayed_spans_total"] == 0 and recovered[DELIVERED] == 0
        batch, = receiver.batches
        assert len(batch["spans"]) == 4 and {s["traceId"] for s in batch["spans"]} == {trace}
    return {"metrics": cut, "network": account, "receiver": batch, "stopped": before,
            "restart_metrics": recovered, "restarted": after}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir()
    binary = args.gateway.resolve(strict=True)
    with documents_server(Peer) as server, tempfile.TemporaryDirectory() as tmp:
        for mode in ("sync", "async"):
            for lock in (False, True):
                key = mode + ("-locked" if lock else "-control")
                result = observe(binary, server, Path(tmp) / (key + ".sqlite"), mode, lock)
                (args.output / (key + ".json")).write_text(json.dumps(result, indent=2) + "\n")
                print(key, "ACK", result["network"]["confirmed"], "ledger", result["stopped"]["wire"],
                      "restart", result["restarted"]["wire"], flush=True)
    print("gateway sha256", digest(binary), "test sha256", digest(Path(__file__)))
