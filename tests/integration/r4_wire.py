"""The whole HTTP body is charged before transmission, even if the response is a refusal."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import tempfile

from l3_async_capacity import issue
from l3_async_export import ledger, receiver_fixture
from m1 import documents_server, gateway_process
from h2_telemetry_retention import wait
from s2_principals import write
from tools.r2_accounting import close
from tools.spool_accounting import PREFIX
from tools.v2_stream_experiment import digest
from u9_telemetry_backoff import metrics


def measure(binary, root, peer, mode, budget, refuse):
    database = root / f"{mode}-{budget}.sqlite"
    with ExitStack() as stack:
        server, env = receiver_fixture(stack, database, ["reject" if refuse else "confirm", "confirm"])
        env["MCPGUARD_OTLP_SPOOL_EXPORT"] = mode
        env["MCPGUARD_OTLP_SPOOL_WIRE_BYTES"] = str(budget)
        with gateway_process(str(binary), peer, env=env) as port:
            for index in range(2):
                issue(port)
                def ready():
                    m = metrics(port)
                    if (not m[PREFIX + "pending"] and m[PREFIX + "budget_spans_total"] +
                            m[PREFIX + "attempt_spans_total"] == 4 * (index + 1)):
                        return m
                snapshot = wait(ready)
    actual = sum(r["body_bytes"] for r in server.records)
    assert actual == snapshot[PREFIX + "export_body_bytes_total"] <= budget
    assert len(server.records) == snapshot["mcpguard_telemetry_export_attempt_total"]
    result = close(snapshot)
    assert result["unknown"] == (4 if refuse else 0)
    assert result["budget_dropped"] == (2 - len(server.records)) * 4
    states = [g[0] for g in ledger(database)["groups"]]
    assert states == ([4] if refuse else [2] * len(server.records)) + [5] * (2 - len(server.records))
    return {"cap": budget, "bytes": actual, "states": states, "closed": result}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="r4-budget-") as tmp, documents_server() as peer:
        root = Path(tmp)
        output = args.output or root / "proof"
        output.mkdir()
        report = {}
        for mode in ("sync", "async"):
            control = measure(binary, root, peer, mode, 65536, False)
            unit = control["bytes"] // 2
            samples = [measure(binary, root, peer, mode, cap, cap == unit) for cap in (0, unit - 1, unit)]
            assert [r["bytes"] for r in samples] == [0, 0, unit]
            report[mode] = [control, *samples]
        write(output / "report.json", report)
        write(output / "manifest.json", {"binary": digest(binary), "runner": digest(Path(__file__)),
                                        "sha256": {"report.json":digest(output / "report.json")}})
        print({k:[r["bytes"] for r in v] for k,v in report.items()})
