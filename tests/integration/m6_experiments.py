"""Run and reconcile security, fault recovery and performance evidence on loopback."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import tempfile

from m1 import documents_server
from m3 import MutableDocuments
from servers.documents import DocumentsHandler
from servers.operations import OperationsHandler
import experiment_faults as faults
import experiment_performance as performance
import experiment_security as security

ROOT = Path(__file__).resolve().parents[2]


def latency_stats(values):
    values = sorted(values)
    return {f"p{p}": values[math.ceil(len(values) * p / 100) - 1] if values else None
            for p in (50, 95, 99)}


def write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list, bool)) else v
                             for k, v in row.items()})


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_security(selection, results):
    positive = sum(x["label"] == "violation" for x in selection)
    policy_only_misses = sum(x["category"] in {
        "fingerprint_drift", "argument_schema", "structured_output_type"
    } for x in selection)
    assert results["direct"]["tp"] == 0
    assert results["pattern"]["tp"] == positive - policy_only_misses, results["pattern"]
    assert results["full"]["tp"] == positive, results["full"]
    assert all(result["fp"] == 0 for result in results.values())


def run(binary, output, smoke):
    security_cases, fault_cases = list(security.cases()), list(faults.cases())
    if smoke:
        security_cases = [x for x in security_cases if x["variant"] in {0, 1} and
                          (x["label"] == "normal" or x["variant"] == 0)]
        fault_cases = [x for x in fault_cases if x["id"] in {
            "lookup-http-503", "compute-repeat", "joint-faults", "operations-unavailable",
            "compute-timeout", "lookup-json"}]
    levels, count, warmup, repeats = ((1,), 4, 1, 1) if smoke else ((1, 10, 50, 100), 120, 12, 2)
    with tempfile.TemporaryDirectory(prefix="mcpguard-experiments-") as path:
        temporary = Path(path)
        with documents_server(MutableDocuments) as docs:
            security_rows = security.run(binary, ROOT, temporary, docs, security_cases)
        security_summary = security.summarize(security_rows, latency_stats)
        if len(security_rows) != len(security_cases) * len(security.ARMS):
            raise RuntimeError("Missing security arm observations")
        verify_security(security_cases, security_summary)
        with documents_server(DocumentsHandler) as docs, documents_server(OperationsHandler) as ops:
            fault_rows = faults.run(binary, temporary, docs, ops, fault_cases)
        faults.verify(fault_cases, fault_rows)
        perf_rows = performance.run(binary, ROOT, temporary, levels, count, warmup, repeats,
                                    latency_stats, smoke)

    output.mkdir(parents=True, exist_ok=False)
    write_csv(output / "security.csv", security_rows)
    write_csv(output / "faults.csv", fault_rows)
    write_csv(output / "performance.csv", perf_rows)
    manifest = {"security": security_cases, "faults": fault_cases, "fault_seed": faults.SEED}
    write_json(output / "manifest.json", manifest)
    cpu = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")), None)
    mem = Path("/proc/meminfo").read_text().splitlines()[0].split()
    write_json(output / "summary.json", {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "profile": "smoke" if smoke else "m6",
        "target": "loopback",
        "build_sha256": sha(binary),
        "security_policy_sha256": sha(ROOT / "configs/security.json"),
        "artifacts_sha256": {p.name: sha(p) for p in output.iterdir()},
        "environment": {"kernel": platform.release(), "architecture": platform.machine(),
                        "python": platform.python_version(), "cpu": cpu, "memory_kib": int(mem[1])},
        "performance_schedule": {"concurrency": levels, "requests_per_level": count,
                                 "warmup_per_level": warmup, "repeats": repeats},
        "rows": {"security": len(security_rows), "faults": len(fault_rows), "performance": len(perf_rows)},
        "security": security_summary,
        "faults": faults.summarize(fault_rows, latency_stats),
        "performance": perf_rows,
    })
    for name in ("security", "faults", "performance"):
        with (output / f"{name}.csv").open(encoding="utf-8", newline="") as report:
            if sum(1 for _ in csv.DictReader(report)) != len(
                    {"security": security_rows, "faults": fault_rows, "performance": perf_rows}[name]):
                raise RuntimeError(f"Could not reconcile rows in {name}.csv")
    print(f"security={len(security_cases)} cases/{len(security_rows)} rows, "
          f"faults={len(fault_cases)} scenarios/{len(fault_rows)} rows, "
          f"performance={len(perf_rows)} rows, output={output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=lambda s: Path(s).resolve(strict=True))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.output:
        if args.output.exists():
            parser.error("--output already exists; choose a new run directory")
        run(args.binary, args.output, args.smoke)
    elif args.smoke:
        with tempfile.TemporaryDirectory(prefix="mcpguard-m6-smoke-") as target:
            run(args.binary, Path(target) / "results", True)
    else:
        parser.error("--output is required for a full run")
