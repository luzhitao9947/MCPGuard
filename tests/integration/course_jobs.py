"""Exercise course job failure, cancellation and timeout on disposable local process groups."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from threading import Event

from u8_experiments import fixture, job, live_group, post, rpc, start, TOKEN, until
from u9_telemetry_backoff import start_collector


class HeldCatalog(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.entered.set()
        self.server.release.wait(4)


def verify(binary, root):
    spec = {"experiment_id": "course", "step": 1}
    with fixture(binary, root, None, course=True) as (admin, data, directory):
        missing = start(admin, spec)
        failed = until(lambda: job(admin, missing, "FAILED"))
        assert failed["exit_code"] != 0 and "session.json" in failed["stderr"]
        assert live_group(directory / failed["result_directory"]) is None
        print("FAILED: missing private session, worker reaped")
        for terminal in ("CANCELLED", "TIMED_OUT"):
            with ExitStack() as stack:
                peer = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), HeldCatalog, bind_and_activate=False))
                peer.server_bind()
                peer.entered, peer.release = Event(), Event()
                start_collector(peer, stack)
                stack.callback(peer.release.set)
                session = root / "session.json"
                session.write_text(json.dumps({"catalog_port": peer.server_port}))
                session.chmod(0o600)
                identifier = start(admin, spec)
                assert peer.entered.wait(8), job(admin, identifier, "FAILED", "TIMED_OUT")
                row = until(lambda: job(admin, identifier, "RUNNING"))
                group = until(lambda: live_group(directory / row["result_directory"]))
                assert group > 1 and group != os.getpgrp()
                if terminal == "CANCELLED":
                    until(lambda: post(admin, f"/experiments/jobs/{identifier}/cancel")[0] == 202)
                else:
                    # Pause only the supervised child group of this test's single-use directory.
                    os.killpg(group, signal.SIGSTOP)
                assert rpc(data, "tools/call", "during-job", TOKEN)[0] == 200
                done = until(lambda: job(admin, identifier, terminal))
                assert done["finished_at"] and done["state"] == terminal
                until(lambda: live_group(directory, group) is None)
                assert rpc(data, "tools/call", "after-job", TOKEN)[0] == 200
                print(terminal, "worker reaped; data plane accessible during and after")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        verify(sys.argv[1], Path(work))
