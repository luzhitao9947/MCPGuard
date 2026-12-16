"""Linux/WSL regression: a killed live launcher must not leave the gateway listening."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from live_service import ports, read_json, running


def released(endpoints):
    for port in endpoints:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(1)


def check(binary, base):
    endpoints = ports()
    assert not set(endpoints).intersection(range(18787, 18791))
    cmd = [sys.executable, "-B", "-m", "tools.live", "--gateway", str(binary), "--state-dir", str(base)]
    for flag, port in zip(("--port", "--admin-port", "--metrics-port", "--probe-port"), endpoints, strict=True):
        cmd.extend([flag, str(port)])

    # Adopt our orphan for waitpid, even when PID 1 in the test environment does not reap.
    pr_set_child_subreaper = 36
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_child_subreaper, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Cannot adopt test gateway")
    with subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, text=True) as owner:
        try:
            assert select.select([owner.stdout], [], [], 35)[0], "Launcher not ready"
            meta = json.loads(owner.stdout.readline())
            assert meta["pid"] == owner.pid and read_json(base / "current.json") == meta
            pid = meta["gateway_pid"]
            fd = os.pidfd_open(pid)
            try:
                assert Path(f"/proc/{pid}/exe").samefile(binary)
                assert int(Path(f"/proc/{pid}/stat").read_text().split()[3]) == owner.pid
                owner.kill()
                assert owner.wait(timeout=5) == -signal.SIGKILL
                exited = bool(select.select([fd], [], [], 10)[0])
                if not exited:  # Clean up only the verified child on a regression.
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                    if not select.select([fd], [], [], 8)[0]:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                _, status = os.waitpid(pid, 0)
                assert exited, f"Gateway {pid} survived launcher exit on ports {endpoints}"
                code = os.waitstatus_to_exitcode(status)
                # A hard parent loss can interrupt cleanup with the configured death signal.
                assert code in (0, -signal.SIGTERM), f"Gateway exit {code} on ports {endpoints}"
            finally:
                os.close(fd)
        finally:
            if owner.poll() is None:
                owner.terminate()
                owner.wait(timeout=12)

    released(endpoints)
    with running(cmd, base) as (restarted, _):
        assert restarted["epoch"] != meta["epoch"]
    released(endpoints)
    print(f"Verified launcher SIGKILL, gateway exit {code}, restart and normal shutdown on ports {endpoints}")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="live-parent-") as tmp:
        check(args.gateway.resolve(strict=True), Path(tmp))
