"""Optional bounded JSONL spans for Python Agents and local MCP servers."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
import re
import secrets
from threading import Lock
import time


CARRIER = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_append_lock = Lock()


def parse(header):
    match = CARRIER.fullmatch(header) if isinstance(header, str) else None
    if match and int(match[1], 16) and int(match[2], 16):
        return match[1], match[2], bool(int(match[3], 16) & 1)
    return None


@dataclass
class Span:
    trace_id: str
    span_id: str
    attributes: dict = field(default_factory=dict)
    failed: bool = False
    links: list = field(default_factory=list)

    def carrier(self):
        return f"00-{self.trace_id}-{self.span_id}-01"


@contextmanager
def span(event, parent=None, **attributes):
    path = os.environ.get("MCPGUARD_PY_TRACE_LOG")
    ancestor = parse(parent)
    if not path or (ancestor and not ancestor[2]):
        yield None
        return
    current = Span(ancestor[0] if ancestor else secrets.token_hex(16), secrets.token_hex(8), attributes)
    wall, start = time.time_ns(), time.monotonic_ns()
    try:
        yield current
    except Exception:
        current.failed = True
        raise
    finally:
        result = {"event": event, "trace_id": current.trace_id, "span_id": current.span_id,
                  "start_unix_ns": str(wall), "duration_us": (time.monotonic_ns() - start) // 1000,
                  "sampled": True, "failed": current.failed, "attributes": current.attributes}
        if ancestor:
            result["parent_span_id"] = ancestor[1]
        if current.links:
            result["links"] = current.links
        try:
            payload = (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
            if len(payload) <= 8192:
                # Serialize appends by server threads when the log lives on a WSL-mounted volume.
                with _append_lock:
                    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                    try:
                        os.write(descriptor, payload)
                    finally:
                        os.close(descriptor)
        except OSError:
            pass
