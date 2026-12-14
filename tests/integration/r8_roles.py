"""Local WSL role fixtures. The inference process receives only opaque node names and ports."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from m1 import exchange, message
from s2_principals import ALPHA, BETA, write
from servers import network_diagnostics
from u7_local_model_workflow import fixture


CASES = {
    "development": [("connected", 2), ("wrong_node", 1), ("unreachable", 0)],
    "validation": [("unreachable", 3), ("connected", 0), ("stale", 2)],
    "holdout": [("stale", 0), ("connected", 4), ("wrong_node", 2), ("unreachable", 1),
                ("unavailable", 3), ("unreachable", 0), ("connected", 1), ("wrong_node", 3)],
}


class Observed(network_diagnostics.DiagnosticHandler):
    records = []
    lock = Lock()

    def execute(self, request):
        self.started = False
        return super().execute(request)

    @contextmanager
    def trace_tool(self, name):
        with super().trace_tool(name):
            self.started = True
            yield

    def reply(self, request_id, *, result=None, error=None, status=200):
        if self.started:
            with self.lock:
                self.records.append({"node": self.server.node, "role": self.server.role, "id": request_id,
                                     "status": status, "data": (result or {}).get("structuredContent")})
        super().reply(request_id, result=result, error=error, status=status)


def run(binary, group, root, stop):
    if os.getuid() != 1001:
        raise PermissionError("Unexpected WSL account")
    endpoints, truth = [], {}
    with tempfile.TemporaryDirectory(prefix="r8-") as scratch, ExitStack() as stack:
        stack.enter_context(patch.object(network_diagnostics, "DiagnosticHandler", Observed))
        for i, (kind, count) in enumerate(CASES[group]):
            node = "node_" + sha256(f"r8/{group}/{i}".encode()).hexdigest()[:7]
            folder = Path(scratch) / node
            port = fixture(stack, binary, folder, node, None, separate_roles=True, connected=kind != "unreachable",
                           wrong_node=kind == "wrong_node", stale_metrics=kind == "stale", fail_metrics=kind == "unavailable")
            write(folder / "events.json", [{"node": node, "severity": "info", "message": f"Local reading {j}"}
                                           for j in range(count)])
            trace = uuid4().hex
            tool = "logs__read" if i % 2 else "diagnostics__probe"
            wrong_role = BETA if i % 2 else ALPHA
            status, _ = exchange(port, message("tools/call", "wrong-role", name=tool, arguments={"node": node}),
                                 {"Authorization": "Bearer " + wrong_role, "traceparent": f"00-{trace}-1234567890abcdef-01"})
            if status != 403 or Observed.records:
                raise ValueError("Wrong role reached the protected resource")
            truth[node] = dict(kind=kind, logs=count, wrong_role_http=status, control_trace=trace)
            endpoints.append(dict(node=node, port=port))
        root.mkdir()
        write(root / "endpoints.json", endpoints)
        print("R8 ready", flush=True)
        deadline = monotonic() + 1200
        try:
            while not stop.exists():
                if monotonic() > deadline:
                    raise TimeoutError("Model session exceeded its local budget")
                sleep(.25)
        finally:
            stack.close()
            write(root / "truth.json", truth)
            write(root / "executed.json", Observed.records)
            for node in truth:
                (root / (node + ".jsonl")).write_bytes((Path(scratch) / node / "gateway.jsonl").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument("group", choices=CASES)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.gateway, args.group, args.output, args.output / "done")
