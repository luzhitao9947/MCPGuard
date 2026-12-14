"""Exercise circuit isolation, half-open gating and cancelled probes over real HTTP."""
from concurrent.futures import ThreadPoolExecutor
import sys
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from servers.operations import OperationsHandler
from agents.deterministic import message
from u1_capacity import HeldDocuments, exchange, lookup, metrics, reason_count


OPEN = "gateway_upstream_circuit_open"


def wait_for_holder(count):
    with HeldDocuments.entered:
        assert HeldDocuments.entered.wait_for(lambda: HeldDocuments.count == count, timeout=2)


def scenario(binary):
    env = {**env_for("", "off"), "MCPGUARD_METRICS": "on", "MCPGUARD_CIRCUIT_FAILURES": "2",
           "MCPGUARD_CIRCUIT_OPEN_MS": "500", "MCPGUARD_DEADLINE_MS": "1500"}
    HeldDocuments.count = 0
    HeldDocuments.arrivals = []
    HeldDocuments.release.clear()
    with documents_server(HeldDocuments) as docs, documents_server(OperationsHandler) as ops, \
            gateway_process(binary, docs, ops, env=env) as port, ThreadPoolExecutor(2) as pool:
        old = pool.submit(lookup, port, "stale-success", "hold")
        try:
            wait_for_holder(1)
            assert lookup(port, "failure-1", "upstream_busy")[:2] == (503, "upstream_http_503")
            assert lookup(port, "failure-2", "upstream_busy")[:2] == (503, "upstream_http_503")
        finally:
            HeldDocuments.release.set()
        assert old.result()[0] == 200
        assert lookup(port, "fast-fail")[:2] == (503, OPEN)
        assert "fast-fail" not in HeldDocuments.arrivals

        arithmetic = message("tools/call", "unaffected", name="operations__add", arguments={"left": 7, "right": 8})
        assert exchange(port, arithmetic)[0] == 200
        time.sleep(0.53)
        HeldDocuments.release.clear()
        probe = pool.submit(lookup, port, "half-open", "hold")
        try:
            wait_for_holder(2)
            assert lookup(port, "probe-competition")[:2] == (503, OPEN)
            assert "probe-competition" not in HeldDocuments.arrivals
        finally:
            HeldDocuments.release.set()
        assert probe.result()[0] == 200
        assert lookup(port, "closed")[0] == 200

        for i in range(2):
            assert lookup(port, f"again-{i}", "upstream_busy")[0] == 503
        time.sleep(0.53)
        HeldDocuments.release.clear()
        probe = pool.submit(lookup, port, "probe-deadline", "hold")
        try:
            wait_for_holder(3)
            assert probe.result(timeout=3)[:2] == (504, "gateway_request_deadline")
            assert lookup(port, "after-cancel")[:2] == (503, OPEN)
        finally:
            HeldDocuments.release.set()
        time.sleep(0.53)
        assert lookup(port, "after-recovery")[0] == 200
        assert reason_count(metrics(port), OPEN) == 3


if __name__ == "__main__":
    scenario(sys.argv[1])
    print("Per-upstream circuit, stale completion, single probe and cancelled probe passed")
