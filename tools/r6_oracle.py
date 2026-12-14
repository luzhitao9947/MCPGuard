"""Read only delivered OTLP bodies and permitted audit rows through stdin."""
import json
import sys
from time import process_time_ns

from tools.o7_spool import candidates, collector_rows


def predict(blob):
    start = process_time_ns()
    wire, audit = blob.split(b"\n\n", 1)
    rows = []
    for line in wire.splitlines():
        spans = json.loads(line)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        rows.extend(collector_rows([{"accepted": True, "spans": spans}]))
    rows.extend(json.loads(line) for line in audit.splitlines())
    grouped = process_time_ns()
    predictions = candidates(rows)
    return {"join_cpu_ns": grouped - start, "o7_cpu_ns": process_time_ns() - grouped, "predictions": predictions}


if __name__ == "__main__":
    import resource
    data = sys.stdin.buffer.read(524289)
    if len(data) > 524288:
        raise ValueError("overlong validation input")
    print(json.dumps({**predict(data), "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))
