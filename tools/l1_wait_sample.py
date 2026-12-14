"""Sample only the local supervised workload's main threads, without touching its log files."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic_ns, sleep, time_ns

from long_window_status import ROOT, active_processes, read_json, read_text


def thread(pid):
    path = Path("/proc") / str(pid)
    # Field 22 of /proc/pid/stat is the process start time, relative to boot.
    fields = read_text(path / "stat").rsplit(")", 1)[1].split()
    return int(fields[19]), fields[0], read_text(path / "wchan")


def pressure():
    return {line.split()[0]: int(line.split("total=")[1]) for line in read_text(Path("/proc/pressure/io")).splitlines()}


def snapshot(path, run):
    checked = active_processes(ROOT / run["supervisor"], path.parent, run["binary_sha256"])
    if checked["rate"] != run["rate"] or checked["seconds"] != run["seconds"]:
        raise ValueError("Live process does not match the declared window")
    checkpoint = read_json(path)
    return {"processes": checked, "offered": checkpoint["offered"], "elapsed_s": checkpoint["elapsed_s"],
            "outcomes": checkpoint["counts"], "io_us": pressure(), "wall_ns": time_ns()}


def sample(run, seconds):
    path = ROOT / run["checkpoint"]
    initial = snapshot(path, run)
    targets = {k: initial["processes"][k] for k in ("runner", "gateway")}
    identity = {k: thread(pid)[0] for k, pid in targets.items()}
    data = []
    start = monotonic_ns()
    for n in range(seconds * 5):
        sleep(max(0, (start + n * 200000000 - monotonic_ns()) / 1e9))
        row = {"offset_ms": (monotonic_ns() - start) // 1000000}
        for key, pid in targets.items():
            birth, state, wait = thread(pid)
            if birth != identity[key]:
                raise ValueError("Supervised process was replaced")
            row[key] = state + "/" + wait
        data.append(row)
        if row["offset_ms"] > 200 * n + 200:
            break  # The observer fell behind. Do not burst to catch up.
    final = snapshot(path, run)
    if initial["processes"] != final["processes"] or final["offered"] < initial["offered"]:
        raise ValueError("Window changed during observation")
    return {"experiment_id": run["experiment_id"], "initial": initial, "final": final,
            "delta": dict(Counter(final["outcomes"]) - Counter(initial["outcomes"])),
            "start_ticks": identity, "sample_count": len(data), "planned_samples": seconds * 5,
            "state_counts": {k: Counter(row[k] for row in data) for k in targets}, "observations": data,
            "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest()}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--seconds", type=int, choices=range(10, 121), default=60, metavar="10..120")
    args = cli.parse_args()
    [run] = read_json(ROOT / "NEXT_TASK.json")["running_experiments"]
    print(json.dumps(sample(run, args.seconds)))
