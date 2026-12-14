"""One fixed, loopback-only catalog action for the existing supervised experiment worker."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import time

from agents.deterministic import exchange, message
from tools.trace_report import propagation_graph


def catalog_call(port, token, trace_id=None):
    headers = {"Authorization": "Bearer " + token}
    if trace_id:
        headers["traceparent"] = f"00-{trace_id}-{secrets.token_hex(8)}-01"
    return exchange(port, message("tools/call", "course-fault", name="catalog__inspect", arguments={"label": "demo"}),
                    headers, timeout=4)


def observations(path, offset, identity):
    # Logs are flushed by the telemetry worker. Limit both the time and bytes scanned.
    deadline = time.monotonic() + 2
    group = []
    with path.open("rb") as log:
        log.seek(offset)
        while time.monotonic() < deadline and log.tell() - offset < 512 * 1024:
            pos = log.tell()
            raw = log.readline(16385)
            if len(raw) > 16384:
                raise ValueError("Trace row too large")
            if not raw.endswith(b"\n"):
                log.seek(pos)
                time.sleep(.015)
                continue
            row = json.loads(raw)
            if row["trace_id"] == identity:
                group.append(row)
                if row["event"] == "mcp.gateway.receive":
                    return group
                if len(group) >= 48:
                    break
    raise RuntimeError("Gateway trace incomplete")


def run(output: Path, step: int):
    root = output.parents[2]
    session = root / "session.json"
    for item in (root, session):
        info = item.lstat()
        kind = stat.S_ISDIR if item == root else stat.S_ISREG
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or not kind(info.st_mode):
            raise PermissionError("Expected private local demo directory and session")
    if not 1 <= step <= 5 or session.stat().st_size > 1024 or output.parents[1].name != "jobs":
        raise ValueError("Invalid demo job")
    local = json.loads(session.read_bytes())
    output.mkdir()
    if step == 2:
        # Never edit the live file in place. An interrupted switch cannot truncate it.
        temp = output / "next.txt"
        temp.write_text("schema\n", encoding="ascii")
        temp.replace(root / "catalog.txt")
    status, listing = exchange(local["catalog_port"], message("tools/list", "course-definition"), timeout=2)
    if status != 200 or listing.get("id") != "course-definition":
        raise RuntimeError("Catalog definition unavailable")
    definition, = listing["result"]["tools"]
    if definition["name"] != "inspect":
        raise ValueError("Unexpected fixture tool")
    identity = secrets.token_hex(16)
    path = root / "gateway.jsonl"
    offset = path.stat().st_size
    started = time.monotonic_ns()
    status, reply = catalog_call(local["data_port"], local["token"], identity)
    elapsed = (time.monotonic_ns() - started) // 1000
    if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or reply.get("id") != "course-fault":
        raise ValueError("Invalid catalog RPC response")
    report = {"step": step, "control_epoch": local["control_epoch"], "trace_id": identity,
              "request_id": "course-fault", "tool": "catalog__inspect", "status": status,
              "duration_us": elapsed, "definition": definition, "reply": reply}
    with closing(sqlite3.connect((root / "pins.sqlite").as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        approved, pending = db.execute("SELECT approved,pending FROM tool_pins_v1 WHERE tool=? AND port=0",
                                       ("@registry/catalog__inspect",)).fetchone()
    report.update(approved=approved, pending=pending)
    rows = observations(path, offset, identity)
    report["spans"] = [{"id": r["span_id"], "parent": r.get("parent_span_id"), "event": r["event"],
                        "duration_us": r["duration_us"], "failed": r["failed"],
                        "attributes": {k: v for k, v in r["attributes"].items() if k in (
                            "mcp.security.decision", "mcp.security.reason", "mcp.method", "http.response.status_code",
                            "fault.injected", "fault.rule_id", "fault.value", "fault.injection_point", "fault.outcome")}}
                       for r in rows]
    for name, value in (("report", report), ("trace", propagation_graph(rows))):
        body = json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
        if len(body) > 65536 or local["token"].encode() in body:
            raise ValueError("Unsafe demo result")
        (output / (name + ".json")).write_bytes(body)
