"""Frozen R9 workload descriptors and durable local-file primitives."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from time import monotonic_ns, time_ns


ROOT = Path(__file__).resolve().parents[1]
PERIOD = 3
KINDS = ("documents", "catalog", "add", "stream", "deny", "cancel")
OFFSETS = (0, 20, 500, 1000, 1500, 2000)
LIMIT = 640 * 1024**2
SETTINGS = {
    "MCPGUARD_METRICS": "on", "MCPGUARD_SECURITY": "full", "MCPGUARD_FIRST_TRUST": "explicit",
    "MCPGUARD_QUEUE_POLICY": "adaptive-branch", "MCPGUARD_MAX_ACTIVE": "4", "MCPGUARD_MAX_QUEUE": "8",
    "MCPGUARD_QUEUE_MS": "1500", "MCPGUARD_DEADLINE_MS": "3000", "MCPGUARD_OTLP_SPOOL_EXPORT": "async",
    "MCPGUARD_OTLP_SPOOL_WIRE_GROUPS": "8", "MCPGUARD_OTLP_SPOOL_WIRE_POLICY": "critical-single",
    "MCPGUARD_OTLP_SPOOL_WIRE_BYTES": str(192 * 1024**2),
    "MCPGUARD_OTLP_SPOOL_PROFILE": "boundary", "MCPGUARD_OTLP_SPOOL_ROWS": "128",
    "MCPGUARD_OTLP_SPOOL_PAYLOAD_KIB": "512", "MCPGUARD_OTLP_SPOOL_DATABASE_KIB": "2048",
}
JOURNALS = ("plan.jsonl", "responses.jsonl", "upstream.jsonl", "gateway.jsonl", "collector.jsonl", "timeline.jsonl")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def program():
    files = ("docs/r9-protocol.md", "tests/integration/r9_mixed.py", "tools/r9_common.py",
             "tools/r9_supervise.py", "tools/r9_validate.py", "tools/r2_accounting.py",
             "tools/spool_accounting.py", "tools/s11_semantic_acceptance.py", "agents/deterministic.py",
             "servers/documents.py", "servers/operations.py", "tests/integration/m1.py",
             "tests/integration/s2_principals.py",
             "tests/integration/u3_registry.py", "tests/integration/u3_multitool.py",
             "tests/integration/u9_telemetry_backoff.py", "tools/v2_soak.py", "tools/v2_stream_experiment.py",
             "tests/integration/h2_telemetry_retention.py", "tests/integration/m4.py")
    return {name: digest(ROOT / name) for name in files}


def identity(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    return {"pid": pid, "start_ticks": int(fields[19]), "parent": int(fields[1])}


def stamp():
    return {"mono_ns": monotonic_ns(), "wall_ns": time_ns()}


def planned(nonce, index):
    cycle, slot = divmod(index, len(KINDS))
    key = sha256(f"{nonce}/{index}".encode()).hexdigest()
    return {"id": str(index), "trace_id": key[:32], "parent": key[32:48],
            "kind": KINDS[slot] if index >= 0 else "enroll", "actor": (cycle + slot) % 2 if index >= 0 else 0,
            "offset_ns": (cycle * PERIOD * 1000 + OFFSETS[slot]) * 10**6 if index >= 0 else None}


def line(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def sync(stream):
    stream.flush()
    os.fsync(stream.fileno())


def save(path, value):
    temp = path.with_suffix(".new")
    with temp.open("xb") as stream:
        stream.write(line(value))
        sync(stream)
    os.replace(temp, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def footprint(output):
    sizes = []
    for path in output.rglob("*"):
        try:
            if path.is_file():
                sizes.append(path.stat())
        except FileNotFoundError:
            # SQLite can finish and remove its transient rollback journal during sampling.
            if not path.name.endswith("-journal"):
                raise
    return {"bytes": sum(s.st_size for s in sizes), "allocated": sum(s.st_blocks * 512 for s in sizes)}
