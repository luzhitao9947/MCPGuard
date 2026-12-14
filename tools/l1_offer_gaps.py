"""Attribute client omissions by planned offer index, independent of completion order."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path


def describe(directory, start, stop):
    meta = json.loads((directory / "experiment.json").read_bytes())
    rate = meta["rate"]
    if not (0 <= start < stop <= meta["duration_seconds"] and start % 10 == stop % 10 == 0):
        raise ValueError("Use complete ten-second intervals within the planned run")
    low, high = start * rate, stop * rate
    rows = [None] * (high - low)
    checksum = sha256()
    with (directory / "requests.csv").open("rb") as stream:
        if stream.readline().strip() != b"index,kind,status,client_state,schedule_lag_us,result_us,stream_progress":
            raise ValueError("Unsupported offer format")
        for line in stream:
            if not line.endswith(b"\n"):
                break
            index, kind, status, state, *_ = line.decode("ascii").rstrip().split(",")
            i = int(index)
            if not low <= i < high:
                continue
            if rows[i - low] is not None or kind != meta["mix"][i % len(meta["mix"])]:
                raise ValueError(f"Repeated or mislabeled offer {i}")
            rows[i - low] = status if state == "answered" else state
            checksum.update(line)
    if None in rows:
        raise ValueError("Selected interval still has unrecorded outcomes")
    totals = Counter(rows)
    def by_second(label):
        return [sum(value == label for offset, value in enumerate(rows) if (offset // rate) % 10 == second)
                for second in range(10)]
    bursts, length = [], 0
    for outcome in [*rows, None]:
        if outcome == "schedule_miss":
            length += 1
        elif length:
            bursts.append(length)
            length = 0
    return {"gateway_sha256": meta["gateway_sha256"], "runner_sha256": meta["runner_sha256"],
            "selected_csv_sha256": checksum.hexdigest(), "planned_seconds": [start, stop], "offers": len(rows),
            "counts": totals, "offers_per_phase_second": len(rows) // 10,
            "schedule_miss_by_phase_second": by_second("schedule_miss"),
            "capacity_miss_by_phase_second": by_second("capacity_miss"),
            "miss_runs": len(bursts), "max_consecutive_schedule_miss": max(bursts, default=0)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("--interval", type=int, nargs=2, action="append", required=True)
    args = cli.parse_args()
    print(json.dumps([describe(args.directory, *interval) for interval in args.interval], indent=2))
