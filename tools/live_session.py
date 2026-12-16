"""Inspect or stop one verified Linux/WSL live session. Never signal by bare PID."""
import argparse
from contextlib import ExitStack, closing
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import time

from tools.live import HOME, ROOT


def private_file(path, limit=16384):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError
        return src.read(limit)


def owner(folder):
    """The lock, not a stale current.json, identifies the running launcher."""
    lock = folder / "owner.lock"
    try:
        info = lock.lstat()
    except FileNotFoundError:
        return None
    directory = folder.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
            or directory.st_mode & 0o077):
        raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError
    key = os.major(info.st_dev), os.minor(info.st_dev), info.st_ino
    for line in Path("/proc/locks").read_text().splitlines():
        cols = line.split()
        if cols[1:4] == ["FLOCK", "ADVISORY", "WRITE"]:
            major, minor, ino = cols[5].split(":")
            if (int(major, 16), int(minor, 16), int(ino)) == key:
                return int(cols[4])
    return None


def sockets(proc):
    result = set()
    for fd in (proc / "fd").iterdir():
        try:
            result.add(os.readlink(fd))
        except FileNotFoundError:
            pass  # A concurrent client disconnected.
    return result


def listeners(ports):
    """Return only listeners. TIME_WAIT and connected sockets do not own the ports."""
    found = {}
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        address, port = fields[1].split(":")
        port = int(port, 16)
        if fields[3] == "0A" and port in ports and address in ("0100007F", "00000000"):
            if port in found or address != "0100007F":
                raise ValueError
            found[port] = f"socket:[{fields[9]}]"
    return found


def admin_state(folder, gateway, child_fd, port):
    # Pin the connection first. A different service could bind after the listener check.
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
        conn.connect()
        conn.auto_open = 0
        local = f"0100007F:{port:04X}"
        remote = f"0100007F:{conn.sock.getsockname()[1]:04X}"
        for _ in range(30):
            held = sockets(gateway)
            rows = (line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:])
            if any(r[1:4] == [local, remote, "01"] and f"socket:[{r[9]}]" in held for r in rows):
                break
            time.sleep(.01)
        else:
            raise ValueError
        token = private_file(folder / "reader.token", 65).decode("ascii").strip()
        if not re.fullmatch("[0-9a-f]{64}", token) or select.select([child_fd], [], [], 0)[0]:
            raise ValueError
        conn.request("GET", "/state", headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError
        return json.loads(response.read(65536))


def inspect(folder, ports, stop):
    pid = owner(folder)
    bound = listeners(ports)
    if pid is None:
        if bound:
            return dict(status="conflict", reason="Ports occupied without a live launcher lock")
        return dict(status="stopped")
    current = folder / "current.json"
    if not current.is_file():
        return dict(status="starting", reason="Launcher lock held, waiting for session metadata")
    meta = json.loads(private_file(current))
    run = Path(meta["directory"])
    child = meta["gateway_pid"]
    data, admin, metrics, probe = ports
    if (meta["pid"] != pid or run.parent != folder or not run.name.startswith("run-") or run.is_symlink()
            or json.loads(private_file(run / "session.json")) != meta
            or meta["console_url"] != f"http://127.0.0.1:{admin}/"
            or meta["data_url"] not in (f"http://127.0.0.1:{data}/mcp", f"http://127.0.0.1:{data}/mcp/legacy")
            or meta["revision"] not in (1, 2) or not re.fullmatch("live-[0-9a-f]{12}", meta["instance"])
            or not re.fullmatch("[0-9a-f]{32}", meta["epoch"])):
        raise ValueError
    with ExitStack() as stack:
        launch_fd = os.pidfd_open(pid)
        stack.callback(os.close, launch_fd)
        child_fd = os.pidfd_open(child)
        stack.callback(os.close, child_fd)
        launcher, gateway = Path(f"/proc/{pid}"), Path(f"/proc/{child}")
        args = (launcher / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        module = args.index(b"-m")
        binary = Path(os.fsdecode(args[args.index(b"--gateway") + 1]))
        if (launcher.stat().st_uid != os.getuid() or gateway.stat().st_uid != os.getuid()
                or not (launcher / "cwd").samefile(ROOT) or args[module + 1] != b"tools.live"
                or not (launcher / "exe").resolve().name.startswith("python")
                or not (gateway / "exe").samefile(ROOT / binary)
                or int((gateway / "stat").read_text().rsplit(")", 1)[1].split()[1]) != pid
                or not {bound[data], bound[admin]} <= sockets(gateway)
                or not {bound[metrics], bound[probe]} <= sockets(launcher)):
            raise ValueError
        view = admin_state(folder, gateway, child_fd, admin)
        if (view["instance_id"] != meta["instance"] or view["control_epoch"] != meta["epoch"]
                or not view["live_calls"] or {u["id"]: u["port"] for u in view["upstreams"]} != {
                    "metrics": metrics, "diagnostics": probe}
                or owner(folder) != pid or listeners(ports) != bound or json.loads(private_file(current)) != meta
                or select.select([launch_fd, child_fd], [], [], 0)[0]):
            raise ValueError
        if not stop:
            return dict(status="ready", pid=pid, gateway_pid=child, instance=meta["instance"],
                        epoch=meta["epoch"], revision=meta["revision"])
        signal.pidfd_send_signal(launch_fd, signal.SIGTERM)
        if (select.select([launch_fd], [], [], 12)[0] and select.select([child_fd], [], [], 2)[0]
                and owner(folder) is None and not listeners(ports)):
            return dict(status="stopped")
        return dict(status="conflict", reason="Stop not confirmed, check processes and listeners")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("status", "stop"))
    cli.add_argument("--state-dir", type=Path, default=HOME)
    for i, name in enumerate(("port", "admin-port", "metrics-port", "probe-port"), 18787):
        cli.add_argument("--" + name, type=int, default=i)
    opts = cli.parse_args()
    endpoints = [opts.port, opts.admin_port, opts.metrics_port, opts.probe_port]
    try:
        if len(set(endpoints)) != 4 or not all(0 < p < 65536 for p in endpoints):
            raise ValueError
        result = inspect(opts.state_dir.expanduser().absolute(), endpoints, opts.action == "stop")
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError, HTTPException):
        result = dict(status="conflict", reason="Cannot verify live session ownership or state")
    result["ports"] = dict(zip(("data", "admin", "metrics", "diagnostics"), endpoints))
    print(json.dumps(result))
