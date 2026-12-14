"""Append completion records without doing file I/O on the arrival or HTTP threads."""
import json
from os import fsync
from threading import Condition, Thread

from tools.s11_semantic_acceptance import decode


MAX_OFFERS = 35000


class OfferJournal:
    def __init__(self, path, interval):
        if not 1 <= interval <= MAX_OFFERS:
            raise ValueError("Invalid checkpoint interval")
        self.path = path
        self.interval = interval
        self.condition = Condition()
        self.pending = []
        self.recorded = 0
        self.syncs = 0
        self.largest_batch = 0
        self.stopping = False
        self.failure = None
        self.writer = Thread(target=self._write, name="l1-checkpoint")

    def __enter__(self):
        self.writer.start()
        return self

    def record(self, row):
        # The caller owns the rows and starts offline enrichment only after __exit__.
        with self.condition:
            if self.failure:
                raise self.failure
            if self.stopping or self.recorded >= MAX_OFFERS:
                raise ValueError("Checkpoint is closed or the offer budget is exhausted")
            self.recorded += 1
            self.pending.append(row)
            if len(self.pending) == self.interval:
                self.condition.notify()

    def _write(self):
        try:
            with self.path.open("x", encoding="utf-8", newline="\n") as stream:
                while True:
                    with self.condition:
                        self.condition.wait_for(lambda: self.stopping or len(self.pending) >= self.interval)
                        if not self.pending:
                            return
                        batch, self.pending = self.pending, []
                    for row in batch:
                        stream.write(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n")
                    stream.flush()
                    fsync(stream.fileno())
                    self.syncs += 1
                    self.largest_batch = max(self.largest_batch, len(batch))
        except Exception as error:
            with self.condition:
                self.failure = error

    def __exit__(self, *_):
        with self.condition:
            self.stopping = True
            self.condition.notify()
        self.writer.join()
        if self.failure:
            raise self.failure


def verify_journal(directory, planned):
    expected = decode((directory / "requests.json").read_text(encoding="utf-8"))
    if not 0 < planned <= MAX_OFFERS or not isinstance(expected, list) or len(expected) != planned:
        raise ValueError("Request count differs from the offer plan")
    # requests.json is ordered by offer ID; journal entries are in completion order.
    with (directory / "requests.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                raise ValueError("Truncated checkpoint record")
            row = decode(line)
            identity = row.get("id") if isinstance(row, dict) else None
            if type(identity) is not int or not 0 <= identity < planned or expected[identity] is None:
                raise ValueError("Unexpected or duplicate checkpoint identity")
            current = expected[identity]
            if not isinstance(current, dict):
                raise ValueError("Invalid final request row")
            current.pop("phases", None)
            if json.dumps(row, sort_keys=True, allow_nan=False) != json.dumps(current, sort_keys=True, allow_nan=False):
                raise ValueError(f"Raw checkpoint differs from request {identity}")
            expected[identity] = None
    if any(row is not None for row in expected):
        raise ValueError("Incomplete checkpoint ledger")
