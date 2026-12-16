"""Exercise the Linux live session control CLI on an isolated loopback fixture."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from live_service import ports, read_json
from tools.live_session import admin_state


def check(binary, home):
    port, admin, metrics, probe = ports()
    endpoints = dict(data=port, admin=admin, metrics=metrics, diagnostics=probe)
    assert not set(endpoints.values()).intersection(range(18787, 18791))
    opts = ["--state-dir", str(home), "--port", str(port), "--admin-port", str(admin),
            "--metrics-port", str(metrics), "--probe-port", str(probe)]
    cmd = [sys.executable, "-B", "-m"]
    current = home / "current.json"

    def check_cli(action, expected, args=opts):
        result = subprocess.run(cmd + ["tools.live_session", action] + args, cwd=ROOT, timeout=20,
                                capture_output=True, check=True)
        assert not result.stderr and len(result.stdout.splitlines()) == 1
        assert all(token.read_bytes().strip() not in result.stdout for token in home.glob("*.token"))
        reply = json.loads(result.stdout)
        assert reply["status"] == expected, reply
        if args == opts:
            assert reply["ports"] == endpoints
        return reply

    check_cli("status", "stopped")
    assert not list(home.iterdir())
    current.write_text('{"pid":1}')
    check_cli("stop", "stopped")
    current.unlink()
    with (home / "owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        check_cli("status", "starting")
        check_cli("stop", "starting")
    with socket.socket() as blocked:
        blocked.bind(("127.0.0.1", admin))
        blocked.listen()
        check_cli("stop", "conflict")
        assert not select.select([blocked], [], [], 0)[0]

    with subprocess.Popen(cmd + ["tools.live", "--gateway", str(binary)] + opts,
                          cwd=ROOT, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 35)[0]
            meta = json.loads(proc.stdout.readline())
            assert meta["pid"] == proc.pid and meta == read_json(current)
            session = Path(meta["directory"]) / "session.json"
            ready = check_cli("status", "ready")
            assert all(ready[k] == meta[k] for k in ("pid", "gateway_pid", "epoch", "instance", "revision"))

            # Stale manifest, then matching files with an epoch rejected by the running gateway.
            stale = json.dumps(dict(meta, epoch="0" * 32))
            current.write_text(stale)
            check_cli("stop", "conflict")
            session.write_text(stale)
            check_cli("stop", "conflict")
            session.write_text(json.dumps(meta))
            current.write_text(json.dumps(meta))
            assert proc.poll() is None
            reader = home / "reader.token"
            reader.rename(home / "original.token")
            reader.symlink_to("original.token")
            check_cli("stop", "conflict")
            reader.unlink()
            (home / "original.token").rename(reader)

            with socket.socket() as other:
                other.bind(("127.0.0.1", 0))
                other.listen()
                foreign = other.getsockname()[1]
                assert foreign not in range(18787, 18791)
                wrong = opts.copy()
                wrong[wrong.index("--admin-port") + 1] = str(foreign)
                check_cli("stop", "conflict", wrong)
                assert not select.select([other], [], [], 0)[0]
                # Simulate a listener replaced just before connect. No reader token may be sent.
                fd = os.pidfd_open(meta["gateway_pid"])
                try:
                    admin_state(home, Path(f"/proc/{meta['gateway_pid']}"), fd, foreign)
                    raise AssertionError("Unexpected reply from foreign listener")
                except ValueError:
                    pass
                finally:
                    os.close(fd)
                other.settimeout(2)
                with other.accept()[0] as peer:
                    peer.settimeout(2)
                    assert not peer.recv(1)
            assert check_cli("status", "ready") == ready
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                check_cli("stop", "stopped")
            assert proc.wait(timeout=3) == 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=12)
    assert not current.exists()
    check_cli("stop", "stopped")
    print(f"Verified live session status, lock, stale state, conflicts, no credential leak and pidfd stop: {endpoints}")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="live-session-") as tmp:
        check(args.gateway.resolve(strict=True), Path(tmp))
