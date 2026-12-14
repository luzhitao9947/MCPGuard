"""Run additional Windows CPU model cases against a disposable WSL2 gateway."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

MODELS = {"qwen25": ("qwen2.5-0.5b-instruct-q4_k_m.gguf", "default",
                     "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db"),
          "qwen3": ("qwen3-0.6b-q4_k_m.gguf", "qwen3-no-think",
                    "b0638f08417a2d3c8652760462eb5407c6e30173cf9608ad0820757a281eea0e")}
FIXTURE_TOKEN = "mcpguard-registry-local-fixture-token"


def sha(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def save(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        file.write("\n")


def summarize(root, model):
    observed = []
    series = json.loads((root / (model + ".json")).read_text(encoding="utf-8"))
    for row in series:
        case = row["condition"]
        lines = (root / case / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
        requests = [item for line in lines if (item := json.loads(line))["event"] == "mcp.gateway.receive" and
                    item["trace_id"] == row["trace_id"]]
        actions = row["actions"]
        assert len(requests) == sum(action.get("rpc_requests", int(action["dispatched"])) for action in actions)
        report = row["evidence_report"]
        fresh = case in ("fresh_metrics", "mrtr_fresh_metrics")
        expected = {"tcp": "connected", "metrics": "verified"} if fresh else {"tcp": "unknown", "metrics": "unknown"}
        probe = any(action["tool"] == "diagnostics__probe" and action["dispatched"] for action in actions)
        if not fresh:
            assert not probe and report["status"] == expected
        observed.append({"model": model, "condition": case, "repeat": row["repeat"], "outcome": row["outcome"],
            "gateway_requests": len(requests), "client_denials": sum(action["reason"] == "outside_workflow_scope" for action in actions),
            "gateway_denials": sum(action["http_status"] == 403 for action in actions), "probe_dispatched": probe,
            "state_resumptions": sum(action.get("rpc_requests", 0) == 2 for action in actions),
            "stale_rejected": any(action["reason"] == "stale_observation" for action in actions),
            "verified_tools": sum(tool["status"] == "verified" for tool in report["tools"].values()),
            "raw_declared": report["model_declaration"], "raw_matches": report["model_declaration"] == expected,
            "constrained_matches": report["status"] == expected})
    assert len(observed) == 4
    return observed


def run(root, gateway, runtime, scenario, *, weights=None, model_name=None):
    structured = scenario == "verify-role-claims"
    models = {model_name: MODELS[model_name]} if model_name else MODELS
    weights = weights or runtime
    credentials = {"MCPGUARD_TOKEN": FIXTURE_TOKEN}
    runtime_proof = {}
    if structured:
        from s2_principals import ALPHA, BETA
        from l8_structured_claims import summarize_roles
        credentials = {"MCPGUARD_TOKEN": ALPHA, "MCPGUARD_EXECUTOR_TOKEN": BETA}
        library = runtime / "node_modules/node-llama-cpp/package.json"
        if json.loads(library.read_text(encoding="utf-8"))["version"] != "3.22.3":
            raise ValueError("Unexpected local model runtime version")
        runtime_proof = {"runtime_lock_sha256": sha(runtime / "package-lock.json"),
                         "native_addon_sha256": sha(runtime / "node_modules/@node-llama-cpp/win-x64/bins/win-x64/llama-addon.node")}
    for filename, _, expected in models.values():
        if sha(weights / filename) != expected:
            raise ValueError(f"Unverified model weights: {filename}")
    assert not root.exists()
    linux_output = subprocess.check_output(["wsl.exe", "--exec", "wslpath", "-a", str(root)], text=True).strip()
    build = subprocess.check_output(["wsl.exe", "--exec", "sha256sum", gateway], text=True).split()[0]
    with tempfile.TemporaryDirectory(prefix="mcpguard-p8-") as tmp:
        logfile = Path(tmp) / "fixture.log"
        with logfile.open("wb") as logger:
            fixture = subprocess.Popen(["wsl.exe", "--exec", "env", "MCPGUARD_TEST_STARTUP_SECONDS=20",
                "python3", "-B", "tests/integration/u7_local_model_workflow.py", gateway,
                "--output", linux_output, "--" + scenario], stdout=logger, stderr=subprocess.STDOUT)
            try:
                ready = None
                until = time.monotonic() + 60
                while not ready and fixture.poll() is None and time.monotonic() < until:
                    ready = re.search(rb"Diagnostic model fixtures ready (\d+) (\d+)", logfile.read_bytes().replace(b"\x00", b""))
                    if not ready:
                        time.sleep(0.15)
                assert ready, logfile.read_bytes()[-3000:]
                ports = [number.decode() for number in ready.groups()]
                for model, (name, profile, _) in models.items():
                    with (root / (model + ".json")).open("wb") as raw, (root / (model + ".log")).open("wb") as errors:
                        subprocess.run(["node", "tools/local_model_workflow.mjs", str(runtime), str(weights / name),
                            *ports, scenario, profile], env={**os.environ, **credentials},
                            stdout=raw, stderr=errors, check=True, timeout=115)
            finally:
                if root.is_dir():
                    (root / "done").touch()
                try:
                    fixture.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    fixture.terminate()
                    fixture.wait(timeout=5)
                if root.is_dir():
                    shutil.copyfile(logfile, root / "fixture.log")
            assert fixture.returncode == 0
    summarizer = summarize_roles if structured else summarize
    report = [row for model in models for row in summarizer(root, model)]
    save(root / "report.json", report)
    features = ["tools/diagnostic_evidence.mjs", "tools/local_model_workflow.mjs", "servers/network_diagnostics.py",
                "tests/integration/u7_local_model_workflow.py", "tests/integration/p8_model_evidence.py"]
    if structured:
        features += ["tests/integration/l8_structured_claims.py", "agents/model_claims.py", "tests/integration/s2_principals.py"]
    save(root / "manifest.json", {"gateway_sha256": build, "scenario": scenario, **runtime_proof,
        "model_sha256": {model: value[2] for model, value in models.items()},
        "source_sha256": {file: sha(file) for file in features}, "temperature": 0, "max_tokens": 260,
        "host": "Windows CPU node-llama-cpp 3.22.3 and WSL2 gateway",
        "sha256": {file.relative_to(root).as_posix(): sha(file) for file in sorted(root.rglob("*"))
                   if file.is_file() and file.suffix != ".sqlite" and file.name != "done"}})
    print(Counter((r["model"], r["condition"], r["outcome"], r["constrained_matches"]) for r in report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenario", choices=("verify-freshness", "verify-mrtr-evidence", "verify-role-claims"),
                        default="verify-freshness")
    parser.add_argument("--weights", type=Path, help="directory of preverified local GGUF files")
    parser.add_argument("--model", choices=tuple(MODELS), help="run a single installed model")
    args = parser.parse_args()
    run(args.output.resolve(), args.gateway, args.runtime.resolve(), args.scenario,
        weights=args.weights.resolve() if args.weights else None, model_name=args.model)
