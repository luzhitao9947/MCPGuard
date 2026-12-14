"""Prepare the distinct 2.3 source candidate and verify the inherited test inventory."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "results/v23-s11-cancel-freeze-20261212"
CORRECTIONS = (
    "include/control_audit.h", "src/routing/control_audit.c", "src/routing/admin_experiments.c",
    "src/routing/reload.c", "src/security/principal.c",
)
ACCEPTANCE = (
    "tests/integration/l0_semantic_lifecycle.py", "tests/integration/l0_full_fault_window.py",
    "tests/integration/l6_commit_gate.c", "tests/integration/l6_commit_publication.py",
    "tests/integration/s11_installed_workflow.py", "tests/unit/l0_semantics_test.py",
    "tests/unit/l0_supervisor_test.py", "tests/unit/s11_timeline_test.py",
    "tests/unit/s11_percentiles_test.py", "tests/unit/s11_live_package_test.py",
    "tools/long_window_status.py", "tools/l0_release_gate.py", "tools/s11_semantic_acceptance.py", "tools/s11_timeline.py",
    "tools/s11_acceptance.py", "tools/package_v23_acceptance.py", "tools/dependency_inventory.py",
    "tools/spool_accounting.py", "tests/integration/l1_cancel_output.py", "tests/integration/l2_catalog_branches.py",
    "tests/integration/l2_catalog_freshness.py", "tests/integration/l3_fallback.py",
    "tests/integration/l7_late_page.py", "tests/integration/l7_page_gate.c",
    "tests/integration/l7_export_init.c", "tests/integration/l7_export_init.py",
    "tests/integration/l3_async_export.py", "tests/integration/l3_export_barrier.py",
)
MAINTENANCE = ROOT / "tools/l0_maintenance.patch"
EXPORT_FIX = ROOT / "tools/l0_export_init.patch"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def source_directory(path):
    return Path((ROOT / "results" / path / "source.txt").read_text().strip()).resolve(strict=True)


def prepare(stage):
    stage.mkdir()
    candidate = stage / "source"
    candidate.mkdir()
    original = source_directory(BASE.name)
    for line in (BASE / "source.sha256").read_text().splitlines():
        expected, name = line.split("  ", 1)
        source = original / name
        if not source.resolve().is_relative_to(original) or digest(source) != expected:
            raise ValueError(f"Frozen source identity failed: {name}")
        (candidate / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, candidate / name)
    prior = (candidate / "CMakeLists.txt").read_text()
    cmake = (ROOT / "CMakeLists.txt").read_text()
    # The 2.3 release keeps the installation rules, L0 evidence and receipt regression.
    start = cmake.index("    add_test(NAME l2.catalog_branches ")
    end = cmake.index("    add_library(l6_commit_gate ", start)
    # Retain the defect regressions without enabling research-only policies.
    checks = cmake[cmake.index("    add_test(NAME l2.catalog_freshness "):cmake.index("    add_test(NAME l3.spool_stages ")]
    checks = checks.replace("$<TARGET_FILE:mcpguard>)", "$<TARGET_FILE:mcpguard> --policy disjoint)")
    checks = checks.replace("$<TARGET_FILE:l7_page_gate>)", "$<TARGET_FILE:l7_page_gate> --policy disjoint)")
    fallback = cmake[cmake.index("    add_test(NAME l3.spool_fallback "):cmake.index("    add_test(NAME l4.boundary ")]
    checks += fallback.replace("$<TARGET_FILE:mcpguard>)", "$<TARGET_FILE:mcpguard> --profiles-23)")
    checks += cmake[cmake.index("    add_test(NAME l1.cancel_output "):cmake.index("    add_test(NAME l1.checkpoint_delivery ")]
    export_start = cmake.index("    add_executable(l7_export_init ")
    export_end = cmake.index("\n", cmake.index("    set_tests_properties(l7.export_init ", export_start))
    export_test = cmake[export_start:export_end + 1]
    checks += export_test.replace("$<TARGET_FILE:l7_export_init>)", "$<TARGET_FILE:l7_export_init> --sync-only)")
    cmake = cmake[:start] + checks + cmake[end:]
    tests = re.compile(r"add_test\(NAME (\S+)")
    extra = set(tests.findall(cmake)) - set(tests.findall(prior))
    if not set(tests.findall(prior)) <= set(tests.findall(cmake)) or extra != {
            "s11.evidence_validators", "l0.semantic_lifecycle", "l0.semantic_verifier",
            "l0.full_fault_window", "l6.commit_publication", "l2.catalog_freshness", "l7.late_page",
            "l1.cancel_output", "l3.spool_fallback", "l7.export_init"}:
        raise ValueError("Release test inventory differs from the declared scope")
    (candidate / "CMakeLists.txt").write_text(cmake)
    for name in CORRECTIONS + ACCEPTANCE:
        shutil.copyfile(ROOT / name, candidate / name)
    # Import the two lifecycle counters from the isolated, tested 2.3 variant.
    l0_source = source_directory("l0-semantic-build-20261213")
    shutil.copyfile(l0_source / "src/net/stats.c", candidate / "src/net/stats.c")
    tested = source_directory("l6-control-recovery-build-20261213")
    for group in ("include", "src"):
        for path in (candidate / group).rglob("*"):
            if path.is_file() and digest(path) != digest(tested / path.relative_to(candidate)):
                raise ValueError(f"Candidate drift from tested C inputs: {path.name}")
    for correction in (MAINTENANCE, EXPORT_FIX):
        applied = subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1"], cwd=candidate,
                                 input=correction.read_bytes(), stdout=subprocess.PIPE, check=True)
        if b"offset" in applied.stdout:
            raise ValueError(f"Unexpected source offsets for {correction.name}")
    shutil.copytree(ROOT / "web-admin", candidate / "web-admin",
                    ignore=shutil.ignore_patterns("node_modules", "dist", ".env*", "*.log", "*.tsbuildinfo"))
    for directory in ("deploy", "network_lab"):
        shutil.copytree(ROOT / directory, candidate / directory, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("Makefile", "README.md", ".env.example"):
        shutil.copyfile(ROOT / name, candidate / name)
    sums = {str(item.relative_to(candidate)): digest(item) for item in sorted(candidate.rglob("*")) if item.is_file()}
    (stage / "source.sha256").write_text("".join(f"{value}  {name}\n" for name, value in sums.items()))
    return {"status": "candidate_inputs_only", "base_source_manifest": digest(BASE / "source.sha256"),
            "maintenance_patch_sha256": digest(MAINTENANCE),
            "export_patch_sha256": digest(EXPORT_FIX),
            "candidate_source_manifest": digest(stage / "source.sha256"), "files": len(sums),
            "inherited_test_count": len(tests.findall(prior)), "additional_tests": sorted(extra),
            "source": str(candidate), "assembly_sha256": digest(Path(__file__))}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", type=Path)
    args = cli.parse_args()
    print(json.dumps(prepare(args.stage.resolve()), indent=2))
