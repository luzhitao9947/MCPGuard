"""Read-only Linux supervisor, frozen image and checkpoint consistency check."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path
from time import monotonic, sleep


ROOT = Path(__file__).resolve().parents[1]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_text(path):
    return path.read_text(encoding="utf-8").strip()


def children(pid):
    root = Path("/proc") / str(pid) / "task"
    leader = root / str(pid)
    found = set()
    for task in root.iterdir():
        if task == leader:
            continue
        try:
            ids = read_text(task / "children")
        except FileNotFoundError:
            # A per-request thread can exit between listing /task and reading it.
            continue
        found.update(map(int, ids.split()))
    found.update(map(int, read_text(leader / "children").split()))
    return found


def command(pid):
    return (Path("/proc") / str(pid) / "cmdline").read_bytes().decode().strip("\0").split("\0")


def exactly_one(values):
    values = list(values)
    if len(values) != 1:
        raise ValueError("Expected one matching supervised process")
    return values[0]


def active_processes(supervisor, directory, image_hash):
    if read_text(supervisor / "boot-id.txt") != read_text(Path("/proc/sys/kernel/random/boot_id")):
        raise ValueError("Supervisor belongs to a previous boot")
    pid_file = supervisor / "linux-supervisor-pid.txt"
    supervisor_pid = int(read_text(pid_file if pid_file.exists() else supervisor / "linux-pid.txt"))
    if str(supervisor / "run.sh") not in command(supervisor_pid):
        raise ValueError("Supervisor command mismatch")
    timeout_pid = exactly_one(pid for pid in children(supervisor_pid) if str(directory) in command(pid))
    runner = exactly_one(pid for pid in children(timeout_pid) if str(directory) in command(pid))
    args = command(runner)
    if "tests/integration/s11_saturation.py" not in args:
        raise ValueError("Unexpected supervised workload")
    gateway = exactly_one(pid for pid in children(runner)
                          if (Path("/proc") / str(pid) / "exe").resolve().name == "mcpguard")
    with (Path("/proc") / str(gateway) / "exe").open("rb") as image:
        observed = file_digest(image, "sha256").hexdigest()
    if observed != image_hash:
        raise ValueError("Running gateway identity differs from frozen binary")
    return {"supervisor": supervisor_pid, "timeout": timeout_pid, "runner": runner, "gateway": gateway,
            "running_sha256": observed, "seconds": int(args[args.index("--seconds") + 1]),
            "rate": int(args[args.index("--rate") + 1])}


def terminal(supervisor, directory, binary_hash, expected):
    names = ("validation", "timeline") if (supervisor / "verified.json").exists() else ("s11_acceptance", "s11_timeline")
    exits = {name: int(read_text(supervisor / f"{name}-exit.txt")) for name in ("supervisor", "experiment", *names)}
    if any(exits.values()):
        raise ValueError(f"Nonzero supervisor exit: {exits}")
    summary = read_json(supervisor / ("verified.json" if names[0] == "validation" else "s11_acceptance.json"))
    timeline = read_json(supervisor / (names[1] + ".json"))
    report = read_json(directory / "report.json")
    if any(item["binary_sha256"] != binary_hash or item["offers"] != expected for item in (summary, timeline)):
        raise ValueError("Terminal proof does not belong to this experiment")
    if (report["terminal"] != "completed" or report["offered"] != expected or report["recorded"] != expected or
            report != read_json(directory / "checkpoint.json") or not summary["staging_drained"] or
            read_json(directory / "manifest.json")["gateway_sha256"] != binary_hash):
        raise ValueError("Incomplete or inconsistent terminal")
    return {"status": "completed_with_supervisor_receipts", "exit_codes": exits, "offers": expected,
            "independent_release_verification_required": True}


def inspect(supervisor, directory, binary_hash, seconds, rate, observe_seconds):
    expected = seconds * rate
    if (supervisor / "supervisor-exit.txt").exists():
        return terminal(supervisor, directory, binary_hash, expected)
    if not directory.exists():
        pid = int(read_text(supervisor / "linux-pid.txt"))
        if (read_text(supervisor / "boot-id.txt") != read_text(Path("/proc/sys/kernel/random/boot_id")) or
                str(supervisor / "run.sh") not in command(pid)):
            raise ValueError("Waiting supervisor is stale")
        return {"status": "waiting_or_preflight", "supervisor": pid}
    design = read_json(directory / "experiment.json")
    if (design["gateway_sha256"], design["duration_seconds"], design["rate"]) != (binary_hash, seconds, rate):
        raise ValueError("Recorded experiment differs from requested plan")
    first = read_json(directory / "checkpoint.json")
    if first["terminal"] == "completed":
        return {"status": "awaiting_supervisor_receipts"}
    processes = active_processes(supervisor, directory, binary_hash)
    if processes["seconds"] != seconds or processes["rate"] != rate:
        raise ValueError("Running workload differs from experiment configuration")
    started = monotonic()
    if observe_seconds:
        sleep(observe_seconds)
    latest = read_json(directory / "checkpoint.json")
    if (supervisor / "supervisor-exit.txt").exists():
        return terminal(supervisor, directory, binary_hash, expected)
    if latest["terminal"] in ("draining", "completed"):
        return {"status": "awaiting_supervisor_receipts"}
    if not (latest["terminal"] == first["terminal"] == "running" and
            0 <= first["recorded"] <= latest["recorded"] <= latest["offered"] <= expected and
            first["offered"] <= latest["offered"] and latest["elapsed_s"] >= first["elapsed_s"]):
        raise ValueError("Checkpoint state or counts inconsistent")
    advanced = latest["offered"] > first["offered"] and latest["recorded"] > first["recorded"]
    return {"status": "live_and_advancing" if advanced else "live_at_observation", "pids": processes,
            "duration_observed_s": monotonic() - started, "planned": expected, "initial_offered": first["offered"],
            "offered": latest["offered"], "recorded": latest["recorded"], "elapsed_s": latest["elapsed_s"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--observe-seconds", type=int, choices=range(0, 46), default=0, metavar="0..45")
    args = cli.parse_args()
    state = read_json(ROOT / "NEXT_TASK.json")
    runs = list(state["running_experiments"])
    if state.get("queued_successor"):
        runs.append(state["queued_successor"])
    result = {}
    for descriptor in runs:
        path = descriptor.get("evidence_if_started") or str(Path(descriptor["checkpoint"]).parent)
        try:
            result[path] = inspect(ROOT / descriptor["supervisor"], ROOT / path, descriptor["binary_sha256"],
                                   descriptor["seconds"], descriptor["rate"], args.observe_seconds)
        except (OSError, ValueError, KeyError, IndexError) as error:
            result[path] = {"status": "inconsistent_or_unavailable", "details": str(error)}
    print(json.dumps(result, indent=2))
    if any(run["status"] == "inconsistent_or_unavailable" for run in result.values()):
        raise SystemExit(1)
