"""Single-owner R9 execution with Linux process identity, bounded watchdog and independent replay."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
from time import monotonic, monotonic_ns

from tools.r9_common import ROOT, LIMIT, JOURNALS, digest, identity, program, save, stamp, sync
from tools.s11_semantic_acceptance import check, decode


BOOT = Path("/proc/sys/kernel/random/boot_id")
FILES = (*JOURNALS, "frozen.json", "setup.json", "checkpoint.json", "terminal.json", "gateway.log")


def load(path):
    return decode(path.read_bytes())


def inspect(directory):
    receipt = directory / "exit.json"
    if receipt.exists():
        return load(receipt)
    frozen = load(directory / "frozen.json")
    check(BOOT.read_text().strip() == frozen["boot"], "different Linux boot")
    supervisor = frozen["supervisor"]
    check(identity(supervisor["pid"]) == supervisor, "stale supervisor")
    if not (directory / "checkpoint.json").exists():
        return {"state": "starting", "supervisor": supervisor}
    progress = load(directory / "checkpoint.json")
    check(progress["nonce"] == frozen["nonce"], "foreign checkpoint")
    if (directory / "terminal.json").exists():
        return {"state": "validating", "sent": progress["sent"]}
    runner, gateway = progress["runner"], progress["gateway"]
    check(runner["parent"] == supervisor["pid"] and gateway["parent"] == runner["pid"] and
          all(identity(item["pid"]) == item for item in (runner, gateway)), "process identity changed")
    check(digest(Path(f"/proc/{gateway['pid']}/exe")) == frozen["gateway"], "live image mismatch")
    return {"state": "running", "runner": runner, "gateway": gateway, "seconds": frozen["seconds"],
            "offers": progress["offers"], "sent": progress["sent"], "checkpoint_ns": progress["mono_ns"],
            "age_s": (monotonic_ns() - progress["mono_ns"]) / 1e9}


def bounded(command, directory, name, timeout, lock):
    with (directory / (name + ".log")).open("xb") as log:
        child = subprocess.Popen(command, cwd=ROOT, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, pass_fds=(lock,),
                                 env={**os.environ, "R9_LOCK_FD": str(lock), "PYTHONDONTWRITEBYTECODE": "1"})
        until = monotonic() + timeout
        try:
            while True:
                try:
                    return child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    check(monotonic() <= until, name + " timed out")
                    if name == "experiment" and (directory / "checkpoint.json").exists():
                        checkpoint = load(directory / "checkpoint.json")
                        check(monotonic_ns() - checkpoint["mono_ns"] < 90 * 10**9, "stale checkpoint")
        finally:
            # Only the new session of this unreaped child is eligible for cleanup.
            if child.poll() is None and os.getpgid(child.pid) == child.pid:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(8)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(5)
            sync(log)


def supervise(binary, directory, expected, seconds):
    os.umask(0o077)
    home = Path.home() / ".cache/mcpguard"
    home.mkdir(parents=True, exist_ok=True)
    with (home / "r9-mixed.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(digest(binary) == expected, "unexpected candidate SHA-256")
        check(shutil.disk_usage(directory.parent).free > LIMIT + 64 * 1024**2, "insufficient space")
        if seconds == 14400:
            fs = subprocess.check_output(["stat", "-f", "-c", "%T", directory.parent], text=True).strip()
            check(fs == "ext2/ext3", "formal data must use native WSL ext4")
        directory.mkdir()
        frozen = {"nonce": secrets.token_hex(16), "seconds": seconds, "gateway": expected, "program": program(),
                  "boot": BOOT.read_text().strip(), "supervisor": identity(os.getpid()), "created": stamp()}
        save(directory / "frozen.json", frozen)
        receipt = {"state": "interrupted", "nonce": frozen["nonce"], "experiment": None, "validation": None}

        def interrupt(signum, _):
            raise RuntimeError(f"Supervisor signal {signum}")

        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, interrupt)
        try:
            args = [sys.executable, "-B", str(ROOT / "tests/integration/r9_mixed.py"), str(binary), str(directory)]
            receipt["experiment"] = bounded(args, directory, "experiment", seconds + 120, lock.fileno())
            check(receipt["experiment"] == 0, "workload did not complete")
            check(digest(binary) == expected and program() == frozen["program"], "frozen inputs changed")
            save(directory / "manifest.json", {name: digest(directory / name) for name in FILES})
            args = [sys.executable, "-B", "-m", "tools.r9_validate", str(directory), "--gateway-sha256", expected]
            receipt["validation"] = bounded(args, directory, "validation", 300, lock.fileno())
            check(receipt["validation"] == 0, "independent validation failed")
            receipt["state"] = "verified" if seconds == 14400 else "probe_verified"
        except BaseException as exc:
            receipt["error"] = str(exc)
            raise
        finally:
            receipt["closed"] = stamp()
            save(directory / "exit.json", receipt)
        return receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("inspect", "probe", "formal"):
        parser = actions.add_parser(action)
        parser.add_argument("directory", type=Path)
        if action != "inspect":
            parser.add_argument("gateway", type=Path)
            parser.add_argument("--gateway-sha256", required=True)
        if action == "probe":
            parser.add_argument("--seconds", type=int, choices=(12, 60), default=12)
    args = cli.parse_args()
    if args.action == "inspect":
        report = inspect(args.directory)
    else:
        report = supervise(args.gateway.resolve(strict=True), args.directory.resolve(), args.gateway_sha256,
                           14400 if args.action == "formal" else args.seconds)
    print(json.dumps(report))
