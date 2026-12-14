"""Check release prerequisites and run the gated local 2.3 candidate verification once."""
import argparse
import fcntl
from hashlib import file_digest
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

if __package__:
    from .long_window_status import terminal
else:
    from long_window_status import terminal


def read(path):
    return json.loads(path.read_text())


def sha(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def check_hashes(base, hashes):
    if not hashes:
        raise ValueError("Empty digest list")
    for relative, expected in hashes.items():
        path = base / relative
        if not path.resolve().is_relative_to(base.resolve()) or path.is_symlink() or sha(path) != expected:
            raise ValueError(f"Source or artifact identity mismatch: {relative}")


def prereqs(root, state):
    plans = [*state["running_experiments"], state["queued_successor"]]
    if sorted((plan["seconds"], plan["rate"]) for plan in plans) != [(14400, 144), (28800, 156)]:
        raise ValueError("Different long-run plan")
    proofs = {}
    for plan in plans:
        name = plan.get("evidence_if_started") or str(Path(plan["checkpoint"]).parent)
        directory = root / name
        supervisor = root / plan["supervisor"]
        expected = plan["seconds"] * plan["rate"]
        proof = terminal(supervisor, directory, plan["binary_sha256"], expected)
        manifest = read(directory / "manifest.json")
        if (manifest["duration_seconds"], manifest["rate"]) != (plan["seconds"], plan["rate"]):
            raise ValueError("Unexpected workload shape")
        proofs[name] = proof
    for label in ("l0-full-window-20261213-r2", "l0-full-window-asan-20261213-r2"):
        directory = root / "results" / label
        check_hashes(directory, read(directory / "manifest.json")["sha256"])
        trial = read(directory / "report.json")
        if trial["security"] != "full" or trial["synthetic_total"] != 42 or any(trial["active_at_end"].values()):
            raise ValueError("Incomplete full-security combination trial")
    return proofs


def candidate_inputs(root, work, inputs=None):
    source = work / "source"
    source_manifest = work / "source.sha256"
    inputs = inputs or root / "results/l0-final-inputs-20261213"
    metadata = read(inputs / "inputs.json")
    if sha(source_manifest) != metadata["candidate_source_manifest"]:
        raise ValueError("Changed source snapshot")
    check_hashes(inputs, {"l0_maintenance.patch": metadata["maintenance_patch_sha256"],
                          "l0_export_init.patch": metadata["export_patch_sha256"],
                          "l0_release_candidate.py": metadata["assembly_sha256"]})
    if "repair_script_sha256" in metadata:
        check_hashes(inputs, {"l0_catalog_repair.py": metadata["repair_script_sha256"]})
    if sha(work / "Debug/mcpguard") != (inputs / "Debug.sha256").read_text().split()[0]:
        raise ValueError("Changed Debug binary")
    check_hashes(source, {line.split("  ", 1)[1]: line.split("  ", 1)[0]
                          for line in source_manifest.read_text().splitlines()})
    web = root / "results/l6-control-web-20261213"
    proofs = read(web / "manifest.json")
    if proofs["vite_exit"] or proofs["typecheck_exit"] or proofs["tests_passed"] != 5:
        raise ValueError("Missing web preparation evidence")
    for relative, expected in proofs["sha256_by_workspace_path"].items():
        if relative.startswith("web-admin/") and sha(source / relative) != expected:
            raise ValueError("Web assets differ from the reviewed inputs")
    check_hashes(root, proofs["sha256_by_workspace_path"])
    binary = work / "Release/mcpguard"
    expected = (inputs / "Release.sha256").read_text().split()[0]
    if sha(binary) != expected:
        raise ValueError("Changed Release binary")
    return source, source_manifest, web, binary, expected


def resume_windows(root, state, source, prior, out):
    # A release test failed after both independent window verifications. The
    # correction may change only proxy.c, never the measured source or receipts.
    inputs = root / "results/l0-final-inputs-20261213"
    original = Path((inputs / "stage.txt").read_text().strip()) / "source"
    def inventory(tree):
        return {n: h for h, n in (line.split("  ", 1) for line in (tree.parent / "source.sha256").read_text().splitlines())}
    before, after = inventory(original), inventory(source)
    if (before.keys() != after.keys() or {name for name in before if before[name] != after[name]} != {"src/net/proxy.c"} or
            (original / "src/net/proxy.c").read_bytes().replace(
                b"if (branch->from_cache) {", b"if (branch->from_cache || !branch->owner->routing->registry) {")
            != (source / "src/net/proxy.c").read_bytes()):
        raise ValueError("Unexpected changes outside the catalog correction")
    previous = read(prior / "steps.json")
    if (previous[-1]["name"] != "Release-ctest" or not previous[-1]["exit_code"] or
            read(prior / "long-window-receipts.json") != prereqs(root, state)):
        raise ValueError("Expected an interrupted candidate regression with unchanged window receipts")
    for name in ("tools/s11_semantic_acceptance.py", "tools/spool_accounting.py"):
        if sha(source / name) != sha(original / name):
            raise ValueError("Window verifier inputs changed")
    accepted = []
    for window in [*state["running_experiments"], state["queued_successor"]]:
        supervisor = root / window["supervisor"]
        receipt = supervisor / ("verified.json" if (supervisor / "verified.json").exists() else "s11_acceptance.json")
        tag = "frozen-" + str(window["seconds"])
        for name in (tag, "scope-" + tag):
            step = previous[len(accepted)]
            directory = window.get("evidence_if_started") or str(Path(window["checkpoint"]).parent)
            if step["name"] != name or step["exit_code"] != 0 or step["argv"][-1] != str(root / directory):
                raise ValueError("Missing independent verification of the same window")
            log = prior / (name + ".log")
            if name == tag and read(log) != read(receipt):
                raise ValueError("Independent proof mismatch")
            if name != tag and read(log)["binary_sha256"] != window["binary_sha256"]:
                raise ValueError("Wrong scope report")
            shutil.copyfile(log, out / log.name)
            accepted.append({**step, "inherited_from": prior.name, "log_sha256": sha(log)})
    return accepted


def execute(root, state, work, out, inputs=None, prior=None):
    source, source_manifest, web, binary, expected = candidate_inputs(root, work, inputs)
    steps = []

    def step(label, args, timeout=180):
        print(f"begin {label}", flush=True)
        with (out / f"{label}.log").open("xb") as log:
            result = subprocess.run(args, cwd=source, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        steps.append({"name": label, "argv": [str(arg) for arg in args], "exit_code": result.returncode})
        (out / "steps.json").write_text(json.dumps(steps, indent=2))
        result.check_returncode()

    # Recheck original per-offer records with the actual checkout used by the long runs.
    freeze = root / "results/v23-s11-cancel-freeze-20261212"
    saved = Path((freeze / "source.txt").read_text().strip())
    recorded = {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in (freeze / "source.sha256").read_text().splitlines()}
    check_hashes(saved, {key: recorded[key] for key in ("tests/integration/s11_saturation.py", "tools/s11_acceptance.py")})
    if prior:
        steps.extend(resume_windows(root, state, source, prior, out))
    for descriptor in ([] if prior else [*state["running_experiments"], state["queued_successor"]]):
        name = descriptor.get("evidence_if_started") or str(Path(descriptor["checkpoint"]).parent)
        directory = root / name
        tag = "frozen-" + str(descriptor["seconds"])
        supervisor = root / descriptor["supervisor"]
        accepted = "verified.json" if (supervisor / "verified.json").is_file() else "s11_acceptance.json"
        step(tag, [sys.executable, "-B", saved / "tools/s11_acceptance.py", directory], 600)
        if read(out / (tag + ".log")) != read(supervisor / accepted):
            raise ValueError(f"Independent outcome verification failed for {name}")
        step("scope-" + tag, [sys.executable, "-B", "tools/s11_semantic_acceptance.py", directory])
    step("debug-configure", ["cmake", "-S", source, "-B", work / "Debug", "-DCMAKE_BUILD_TYPE=Debug",
                             "-DMCPGUARD_SANITIZE=ON", f"-DCMAKE_INSTALL_PREFIX={work / 'test-install'}"])
    for mode in ("Release", "Debug"):
        build = work / mode
        step(mode + "-build", ["cmake", "--build", build, "-j", "2"], 600)
        step(mode + "-ctest", ["ctest", "--test-dir", build, "--output-on-failure", "--no-tests=error", "-j", "1"], 3600)
        if mode == "Release" and sha(binary) != expected:
            raise ValueError("Release build identity changed during the gate")
    candidate_inputs(root, work, inputs)
    step("install", ["cmake", "--install", work / "Release"])
    installed = work / "test-install/bin/mcpguard"
    step("installed-workflow", [sys.executable, "-B", "tests/integration/s11_installed_workflow.py", installed])
    step("web-http", [sys.executable, "-B", "tests/integration/u8_web.py", installed, web / "dist"])
    cache = Path.home() / ".cache/mcpguard"
    step("sdk-legacy", [cache / "u2-sdk/bin/python", "-B", "tests/integration/u2_sdk_probe.py", "--gateway", binary])
    modern = cache / "v21-official-sdk-20261204/bin/python"
    for test in ("s9_downstream_pagination", "p7_subscriptions", "p3_mrtr_registry"):
        step("sdk-" + test, [modern, "-B", f"tests/integration/{test}.py", binary, "--sdk"])
    step("sbom", [sys.executable, "-B", "tools/dependency_inventory.py", binary, out])
    step("spdx-check", [sys.executable, "-m", "jsonschema", "-i", out / "mcpguard.spdx.json",
                        root / "results/v23-s11-sbom-20261212/official-spdx-2.3-schema.json"])
    (out / "manifest.json").write_text(json.dumps({"status": "checks_passed", "gateway_sha256": sha(binary),
        "installed_sha256": sha(installed), "source_manifest": sha(source_manifest),
        "sha256": {path.relative_to(out).as_posix(): sha(path) for path in out.rglob("*") if path.is_file()}}, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--plan", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--wait", action="store_true")
    cli.add_argument("--preflight-only", action="store_true")
    cli.add_argument("--resume-catalog-fix", action="store_true")
    args = cli.parse_args()
    root = args.root.resolve(strict=True)
    state = read(args.plan)
    inputs = root / ("results/l0-corrected-inputs-20261213" if args.resume_catalog_fix else "results/l0-final-inputs-20261213")
    prior = root / "results/l0-final-gate-20261213" if args.resume_catalog_fix else None
    work = Path((inputs / "stage.txt").read_text().strip())
    if args.preflight_only:
        source, source_manifest, web, binary, expected = candidate_inputs(root, work, inputs)
        print(json.dumps({"status": "verified_inputs_only", "source_manifest_sha256": sha(source_manifest),
                          "binary_sha256": expected, "formal_gate_started": False}))
        raise SystemExit(0)
    if args.wait:
        # Keep compilation, entire test suites and native inference out of one another's measurement windows.
        deadline = time.monotonic() + 17 * 3600
        marker = root / ("results/l3-final-supervisor-20261213/exit.txt" if prior else
                         "results/l8-role-supervisor-20261213/activation/exit.txt")
        while not marker.is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("Preceding workloads still lack a terminal")
            time.sleep(45)
    freeze = root / "results/v23-s11-cancel-freeze-20261212"
    with (Path((freeze / "source.txt").read_text().strip()) / ".supervisor-s11-saturation.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proof = prereqs(root, state)
        args.output.mkdir()
        (args.output / "long-window-receipts.json").write_text(json.dumps(proof, indent=2))
        execute(root, state, work, args.output, inputs, prior)
