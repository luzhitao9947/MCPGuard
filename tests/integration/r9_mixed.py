"""R9 child process. Launch through tools.r9_supervise in a new private WSL directory."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import fcntl
from http.client import HTTPConnection, HTTPException
from http.server import HTTPServer
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import sys
import tempfile
from threading import Thread
from time import monotonic_ns, sleep

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message
from h2_telemetry_retention import wait
from m4 import env_for
from s2_principals import ALPHA, BETA, principal, write
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
from tools.r2_accounting import close
from tools.r9_common import (JOURNALS, KINDS, LIMIT, PERIOD, SETTINGS, digest, footprint, identity,
                             line, planned, program, save, stamp, sync)
from tools.s11_semantic_acceptance import ZERO_AT_DRAIN, check, decode
from tools.v2_soak import resource_sample
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish
from u9_telemetry_backoff import Collector, metrics, start_collector


def send(port, case, due):
    kind, key = case["kind"], case["id"]
    if kind in ("enroll", "catalog"):
        rpc = message("tools/list", key)
    elif kind in ("deny", "documents"):
        query = "restricted" if kind == "deny" else "闸门"
        rpc = message("tools/call", key, name="documents__search", arguments={"query": query})
    else:
        rpc = message("tools/call", key, name="operations__add", arguments={"left": 13, "right": 29})
        if kind in ("stream", "cancel"):
            rpc["params"]["_meta"]["progressToken"] = key
    headers = {"Authorization": "Bearer " + (ALPHA, BETA)[case["actor"]], "Content-Type": "application/json",
               "Mcp-Method": rpc["method"], "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION,
               "traceparent": f"00-{case['trace_id']}-{case['parent']}-01"}
    if "name" in rpc["params"]:
        headers["Mcp-Name"] = rpc["params"]["name"]
    row = {"id": key, "sent": False, "start_ns": monotonic_ns()}
    if due is not None and row["start_ns"] - due > 250_000_000:
        return {**row, "error": "late_offer"}
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as connection:
            connection.connect()
            row["connected_ns"] = monotonic_ns()
            connection.request("POST", "/mcp", json.dumps(rpc), headers)
            row.update(sent=True, sent_ns=monotonic_ns())
            with closing(connection.getresponse()) as response:
                row.update(status=response.status, headers_ns=monotonic_ns(), carrier=response.getheader("traceparent"),
                           protocol={10: "HTTP/1.0", 11: "HTTP/1.1"}[response.version],
                           media=response.getheader("Content-Type", "").split(";")[0])
                if kind == "cancel" and row["media"] == "text/event-stream":
                    first = response.readline(8192) + response.readline(8192)
                    row.update(body=first.decode(), cancel_ns=monotonic_ns(), cancelled_after_first_event=True)
                else:
                    row["body"] = response.read(65537).decode()
    except (OSError, HTTPException, UnicodeError) as exc:
        row["error"] = type(exc).__name__
    row["closed_ns"] = monotonic_ns()
    return row


def fixtures(stack, logs):
    def observe(handler, server, key, method):
        trace, span = handler.headers["traceparent"].split("-")[1:3]
        return {"trace_id": trace, "parent_span": span, "id": key, "server": server, "method": method,
                "entered_ns": monotonic_ns(), "client_port": handler.client_address[1],
                "server_port": handler.server.server_port}

    class Documents(DocumentsHandler):
        def dispatch(self, rpc):
            row = observe(self, "documents", rpc["id"], rpc["method"])
            if rpc["method"] == "tools/call":
                sleep(.08)
            super().dispatch(rpc)
            logs["upstream"].write(line({**row, "finished_ns": monotonic_ns()}))

    class Operations(OperationsHandler):
        def fixture_reply(self, key, method, params):
            row = observe(self, "operations", key, method)
            if method == "tools/call" and "progressToken" in params["_meta"]:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                row["progress"] = []
                for n in range(1, 5):
                    event = {"jsonrpc": "2.0", "method": "notifications/progress",
                             "params": {"progressToken": params["_meta"]["progressToken"], "progress": n}}
                    row["progress"].append(monotonic_ns())
                    self.wfile.write(b"data: " + line(event) + b"\n")
                    if KINDS[int(key) % len(KINDS)] == "cancel":
                        self.connection.settimeout(2)
                        try:
                            row["termination"] = "eof" if self.connection.recv(1) == b"" else "unexpected_data"
                        except (ConnectionResetError, socket.timeout) as error:
                            row["termination"] = type(error).__name__
                        row["termination_ns"] = monotonic_ns()
                        break
                    sleep(.012)
                else:
                    result = {"resultType": "complete", "content": [],
                              "structuredContent": {"total": sum(params["arguments"].values())}}
                    self.wfile.write(b"data: " + line({"jsonrpc": "2.0", "id": key, "result": result}) + b"\n")
            else:
                super().fixture_reply(key, method, params)
            logs["upstream"].write(line({**row, "finished_ns": monotonic_ns()}))

    class Receiver(Collector):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            check(self.path == "/v1/traces" and 0 < size < 1024**2, "collector message size")
            raw = self.rfile.read(size)
            check(len(raw) == size and b"\n" not in raw, "invalid POST body")
            logs["collector"].write(raw + b"\n")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    receiver = stack.enter_context(HTTPServer(("127.0.0.1", 0), Receiver, bind_and_activate=False))
    receiver.server_bind()
    start_collector(receiver, stack)
    docs, ops = (stack.enter_context(documents_server(handler)) for handler in (Documents, Operations))
    return {"documents": docs, "operations": ops, "collector": receiver.server_port}


def gateway_env(native, output, ports):
    publish(native / "routes", entry("documents", ports["documents"], max_active=1),
            entry("operations", ports["operations"], "add", max_active=3))
    tools = ["documents__search", "operations__add"]
    write(native / "scope", {"authorization_generation": "r9", "principals": [
          {**principal(f"actor-{i}", f"tenant-{i}", token, tools, False), "max_outstanding": 4}
          for i, token in enumerate((ALPHA, BETA))]})
    write(native / "policy", {"rules": [{"id": "protected", "scope": "arguments", "tool": tools[0],
                                         "action": "DENY", "pattern": "^restricted$"}]})
    return {**env_for("", "off"), **SETTINGS, "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_ROUTE_CONFIG": str(native / "routes"),
            "MCPGUARD_PRINCIPALS_FILE": str(native / "scope"), "MCPGUARD_POLICY": str(native / "policy"),
            "MCPGUARD_BASELINES": str(native / "pins.sqlite"), "MCPGUARD_OTLP_SPOOL": str(native / "spool.sqlite"),
            "MCPGUARD_OTLP_PORT": str(ports["collector"]), "MCPGUARD_TRACE_LOG": str(output / "gateway.jsonl")}


def drained(port):
    current = metrics(port)
    if any(current[key] for key in ZERO_AT_DRAIN):
        return None
    try:
        outcome = close(current)
    except ValueError:
        return None
    if outcome["generated"] and outcome["generated"] == outcome["confirmed"]:
        return current


def pause_until(due):
    while (remaining := due - monotonic_ns()) > 0:
        sleep(remaining / 10**9)


def descriptor_snapshot(pid, port):
    # Async libcurl also owns wakeup sockets. Require only the loopback TCP listener
    # and a stable *whole* descriptor set, including those persistent sockets.
    proc = Path(f"/proc/{pid}")
    previous = None

    def stable():
        nonlocal previous
        try:
            names = sorted(item.readlink().name for item in (proc / "fd").iterdir())
        except FileNotFoundError:
            return None
        tcp = []
        for family in ("tcp", "tcp6"):
            for row in (proc / "net" / family).read_text().splitlines()[1:]:
                fields = row.split()
                if f"socket:[{fields[9]}]" in names:
                    tcp.append([fields[1], fields[3]])
        ready = names == previous and tcp == [[f"0100007F:{port:04X}", "0A"]]
        previous = names
        return {"descriptors": names, "tcp": tcp} if ready else None

    return wait(stable)


def run(binary, output, design):
    nonce, seconds = design["nonce"], design["seconds"]
    worker = identity(os.getpid())
    check(os.getpgrp() == worker["pid"] and identity(worker["parent"]) == design["supervisor"], "unverified supervisor")
    parent_fd = os.pidfd_open(worker["parent"])
    check(os.getppid() == worker["parent"], "supervisor exited before startup")

    def watch():
        # This private process group includes the fixture and the gateway, never the user's shell.
        select.select([parent_fd], [], [])
        os.killpg(os.getpgrp(), signal.SIGTERM)

    Thread(target=watch, daemon=True).start()
    check(digest(binary) == design["gateway"] and program() == design["program"], "candidate changed")
    with ExitStack() as stack:
        native = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=output, prefix="private-")))
        logs = {name.split(".")[0]: stack.enter_context((output / name).open("xb"))
                for name in JOURNALS if name != "gateway.jsonl"}
        for index in range(-1, seconds * 2):
            logs["plan"].write(line(planned(nonce, index)))
        sync(logs["plan"])
        ports = fixtures(stack, logs)
        env = gateway_env(native, output, ports)
        errors = stack.enter_context((output / "gateway.log").open("xb"))
        port, pid = stack.enter_context(gateway_process(str(binary), env=env, stderr=errors, include_pid=True))
        gateway = identity(pid)
        check(digest(Path(f"/proc/{pid}/exe")) == design["gateway"], "live image differs from frozen candidate")
        fields = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        actual = {key.decode("ascii"): value.decode("ascii") for field in fields
                  for key, _, value in [field.partition(b"=")] if key.decode("ascii", "replace") in SETTINGS}
        check(actual == SETTINGS, "gateway settings mismatch")
        enroll = send(port, planned(nonce, -1), None)
        logs["responses"].write(line(enroll))
        check(enroll["status"] == 200 and decode(enroll["body"])["result"]["tools"] == [], "enrollment")
        approvals = {}
        for name in ("documents__search", "operations__add"):
            db = native / "pins.sqlite"
            approvals[name] = pins(db, "@registry/" + name, 0)[1]
            approval(str(binary), db, name, approvals[name])
            check(pins(db, "@registry/" + name, 0) == (approvals[name], None), "pin publication")
        initial = wait(lambda: drained(port), seconds=12)
        before = descriptor_snapshot(pid, port)
        save(output / "setup.json", {"ports": {**ports, "gateway": port}, "initial": initial, "fd": before,
                                    "approvals": approvals, "gateway": gateway, "runner": worker, "settings": actual})
        sent = 0

        def checkpoint(offers):
            check(identity(pid) == gateway, "gateway process changed")
            for stream in logs.values():
                sync(stream)
            with (output / "gateway.jsonl").open("rb") as audit:
                os.fsync(audit.fileno())
            size = footprint(output)
            check(max(size.values()) <= LIMIT and shutil.disk_usage(output).free > 64 * 1024**2, "disk limit")
            snapshot = metrics(port)
            keys = ("proxy_offered_total", "proxy_admitted_total", "proxy_finished_total", "proxy_cancelled_total",
                    "proxy_request_contexts", "upstream_requests", "reactor_timer_lag_peak_us",
                    "telemetry_spool_generated_spans_total", "telemetry_spool_fully_confirmed_spans_total",
                    "telemetry_spool_generated_critical_spans_total", "telemetry_spool_export_body_bytes_total")
            sample = {"nonce": nonce, "gateway": gateway, "runner": worker, "offers": offers, "sent": sent,
                      "resources": resource_sample(pid), "footprint": size,
                      "counters": {key: snapshot["mcpguard_" + key] for key in keys},
                      "journal_bytes": {name: (output / name).stat().st_size for name in JOURNALS}, **stamp()}
            logs["timeline"].write(line(sample))
            sync(logs["timeline"])
            save(output / "checkpoint.json", sample)

        checkpoint(0)
        start = stamp()
        with ThreadPoolExecutor(max_workers=6) as pool:
            for cycle in range(seconds // PERIOD):
                tasks = []
                for slot in range(len(KINDS)):
                    case = planned(nonce, cycle * len(KINDS) + slot)
                    due = start["mono_ns"] + case["offset_ns"]
                    pause_until(due)
                    tasks.append(pool.submit(send, port, case, due))
                for task in tasks:
                    row = task.result(timeout=6)
                    sent += row["sent"]
                    logs["responses"].write(line(row))
                if (cycle + 1) % 10 == 0 and cycle + 1 < seconds // PERIOD:
                    checkpoint((cycle + 1) * len(KINDS))
            pause_until(start["mono_ns"] + seconds * 10**9)
            end = stamp()
        try:
            final = wait(lambda: drained(port), seconds=18)
        except Exception:
            save(output / "drain-failure.json", {"metrics": metrics(port), "sent": sent, "gateway": gateway, **stamp()})
            raise
        after = descriptor_snapshot(pid, port)
        checkpoint(seconds * 2)
        check(digest(Path(f"/proc/{pid}/exe")) == design["gateway"], "gateway image changed")
    # gateway_process verifies a clean exit before the fixture and journals close.
    for name in (*JOURNALS, "gateway.log"):
        with (output / name).open("rb") as stream:
            os.fsync(stream.fileno())
    save(output / "terminal.json", {"start": start, "end": end, "final": final, "fd": after, "gateway": gateway,
                                  "runner": worker, "sent": sent, "gateway_exit": 0, "nonce": nonce,
                                  "footprint": footprint(output), "stopped": stamp()})


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Optimized Python cannot run the acceptance helpers")
    output = Path(sys.argv[2])
    lock = int(os.environ["R9_LOCK_FD"])
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    run(Path(sys.argv[1]), output, decode((output / "frozen.json").read_bytes()))
