"""Verify durable approval failures and request lifetime while the SQLite worker waits."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import errno
import http.client
import json
import os
import select
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from m4 import env_for
from u3_multitool import MultiDocuments, approval, multi_entry, reset
from u3_registry import TOKEN, pins, publish
from u3_snapshot import rpc, wait_for


KEY = "@registry/reader__search"


def reason(port, method="tools/call"):
    status, _, body = rpc(port, method, token=TOKEN)
    return status, body["error"]["data"]["reason"]


def durable(binary, env, database):
    with gateway_process(binary, env=env) as port:
        with closing(sqlite3.connect(database, timeout=0)) as reader:
            reader.execute("BEGIN")
            assert reader.execute("SELECT * FROM tool_pins_v1").fetchall() == []
            assert reason(port) == (403, "baseline_unavailable")
            assert reader.execute("SELECT * FROM tool_pins_v1").fetchall() == []
            reader.rollback()
        assert pins(database, KEY, 0) is None
        assert reason(port) == (403, "definition_quarantined")
        approved, pending = pins(database, KEY, 0)
        assert approved is None and pending
        with closing(sqlite3.connect(database, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            approval(binary, database, "reader__search", pending, False)
            assert reason(port) == (403, "baseline_unavailable")
            writer.rollback()
        assert not MultiDocuments.business
        assert pins(database, KEY, 0) == (None, pending)
        approval(binary, database, "reader__search", pending)
        assert pins(database, KEY, 0) == (pending, None)
        assert rpc(port, "tools/call", token=TOKEN)[0] == 200


def acquire_gate(fifo):
    stop = time.monotonic() + 5
    while time.monotonic() < stop:
        try:
            return os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise
            time.sleep(0.01)
    raise AssertionError("SQLite write did not arrive at the gate")


def metric(port, name):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=1)) as conn:
        conn.request("GET", "/metrics", headers={"Authorization": "Bearer " + TOKEN})
        response = conn.getresponse()
        assert response.status == 200
        for line in response.read().decode().splitlines():
            if line.startswith(name + " "):
                return int(line.split()[1])
    raise AssertionError(f"Metric unavailable: {name}")


def send_call(port, request_id):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    payload = message("tools/call", request_id, name="reader__search", arguments={"query": request_id})
    try:
        client.request("POST", "/mcp", json.dumps(payload), {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call", "Mcp-Name": "reader__search",
            "Authorization": "Bearer " + TOKEN, "Connection": "close"})
    except Exception:
        client.close()
        raise
    return client


def preload(binary, gate):
    # The ASan runtime must precede test libraries in the preload order.
    linked = subprocess.check_output(["ldd", binary], text=True)
    asan = [line.split("=>")[1].split()[0] for line in linked.splitlines() if "libasan.so" in line]
    return ":".join([*asan, gate])


def stalled(binary, gate, root, env):
    MultiDocuments.business.clear()
    fifo = root / "sqlite-step.fifo"
    os.mkfifo(fifo)
    env = {**env, "LD_PRELOAD": preload(binary, gate),
           "MCPGUARD_TEST_SQLITE_GATE": str(fifo), "MCPGUARD_DEADLINE_MS": "1600"}
    with gateway_process(binary, env=env) as port, ThreadPoolExecutor(1) as pool:
        with closing(send_call(port, "disconnected")):
            fd = acquire_gate(fifo)
        try:
            wait_for(lambda: metric(port, "mcpguard_proxy_cancelled_total") == 1)
            expired = pool.submit(rpc, port, "tools/call", "deadline", TOKEN)
            assert rpc(port, "server/discover", token=TOKEN)[0] == 200
            assert expired.result(timeout=3)[0] == 504
            assert not MultiDocuments.business
        finally:
            os.close(fd)
        assert rpc(port, "tools/call", "after-release", TOKEN)[0] == 200
        assert MultiDocuments.business == ["search"]


def bounded(binary, gate, root, env):
    MultiDocuments.business.clear()
    fifo = root / "sqlite-queue.fifo"
    os.mkfifo(fifo)
    env = {**env, "LD_PRELOAD": preload(binary, gate),
           "MCPGUARD_TEST_SQLITE_GATE": str(fifo), "MCPGUARD_MAX_ACTIVE": "64"}
    with gateway_process(binary, env=env) as port:
        with ExitStack() as clients:
            first = clients.enter_context(closing(send_call(port, "hold-0")))
            fd = acquire_gate(fifo)
            clients.callback(os.close, fd)
            by_socket = {first.sock: ("hold-0", first)}
            for i in range(1, 40):
                key = f"hold-{i}"
                conn = clients.enter_context(closing(send_call(port, key)))
                by_socket[conn.sock] = (key, conn)
            rejected = 0
            end = time.monotonic() + 4
            while rejected < 8 and time.monotonic() < end:
                ready, _, _ = select.select(by_socket, [], [], max(0, end - time.monotonic()))
                for sock in ready:
                    key, conn = by_socket.pop(sock)
                    response = conn.getresponse()
                    body = json.loads(response.read())
                    assert response.status == 403 and body["id"] == key
                    assert body["error"]["data"]["reason"] == "baseline_unavailable"
                    rejected += 1
            assert rejected == 8 and not MultiDocuments.business
            wait_for(lambda: metric(port, "mcpguard_upstream_requests") == 0)
            assert metric(port, "mcpguard_proxy_active_requests") == 32
            for _, conn in by_socket.values():
                conn.close()
            wait_for(lambda: metric(port, "mcpguard_proxy_active_requests") == 0)
        wait_for(lambda: rpc(port, "tools/call", "after-saturation", TOKEN)[0] == 200)
        assert MultiDocuments.business == ["search"]


def run(binary, gate):
    reset()
    with tempfile.TemporaryDirectory() as directory, documents_server(MultiDocuments, backlog=64) as upstream:
        root = Path(directory)
        path = root / "routes.json"
        database = root / "pins.sqlite3"
        policy = root / "policy.json"
        policy.write_text('{"rules":[]}', encoding="utf-8")
        publish(path, multi_entry(upstream))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(path),
               "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(database),
               "MCPGUARD_METRICS": "on"}
        durable(binary, env, database)
        stalled(binary, gate, root, env)
        bounded(binary, gate, root, env)
    print("SQLite commit and approval failures, Reactor isolation, disconnect and deadline passed")


if __name__ == "__main__":
    run(*sys.argv[1:])
