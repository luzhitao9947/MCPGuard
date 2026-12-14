"""Run only the failed local case. Compare wall and monotonic time without changing either."""
from pathlib import Path
import json
import ssl
import sys
import tempfile
from threading import Event, Thread
from time import monotonic_ns, time_ns

src = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(src / "tests/integration"))
import p5_upstream_bearer as fixture


def probe(binary, out):
    stamps, certs = [], []
    stop = Event()
    original = fixture.certificate

    def sample():
        while not stop.wait(.005):
            stamps.append([time_ns(), monotonic_ns()])

    def observe(*args):
        pair = original(*args)
        parsed = ssl._ssl._test_decode_cert(str(pair[0]))
        certs.append({"not_before": parsed["notBefore"], "not_after": parsed["notAfter"],
                      "wall_ns": time_ns(), "mono_ns": monotonic_ns()})
        return pair

    fixture.certificate = observe
    worker = Thread(target=sample)
    worker.start()
    evidence = {}
    try:
        with tempfile.TemporaryDirectory(prefix="l10-tls-") as root:
            evidence["result"] = fixture.verify(str(binary), Path(root))
    finally:
        stop.set()
        worker.join()
        steps = [b[0] - a[0] - (b[1] - a[1]) for a, b in zip(stamps, stamps[1:])]
        evidence.update(sample_count=len(stamps), min_clock_offset_step_ns=min(steps, default=None),
                        max_clock_offset_step_ns=max(steps, default=None), certificates=certs)
        with out.open("x") as log:
            json.dump(evidence, log, indent=2)


probe(Path(sys.argv[2]), Path(sys.argv[3]))
