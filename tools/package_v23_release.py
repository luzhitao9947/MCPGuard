"""Package the independently gated 2.3 source, executables, and raw terminal window evidence."""
import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED

from tools.l0_release_gate import candidate_inputs, check_hashes, prereqs, read, sha
from tools.package_v23_acceptance import collect, sums

ROOT = Path(__file__).resolve().parents[1]
STEPS = ("frozen-14400", "scope-frozen-14400", "frozen-28800", "scope-frozen-28800", "debug-configure",
         "Release-build", "Release-ctest", "Debug-build", "Debug-ctest", "install", "installed-workflow",
         "web-http", "sdk-legacy", "sdk-s9_downstream_pagination", "sdk-p7_subscriptions",
         "sdk-p3_mrtr_registry", "sbom", "spdx-check")


def require_checks(gate, manifest, total):
    if manifest["status"] != "checks_passed":
        raise ValueError("Release gate has not passed")
    hashes = manifest["sha256"]
    needed = {"steps.json", "long-window-receipts.json", "mcpguard.spdx.json", "installed-packages.json",
              *(s + ".log" for s in STEPS)}
    if not needed <= hashes.keys():
        raise ValueError("Release gate evidence is incomplete")
    check_hashes(gate, hashes)
    steps = read(gate / "steps.json")
    if [s["name"] for s in steps] != list(STEPS) or any(s["exit_code"] != 0 for s in steps):
        raise ValueError("Missing, duplicated or failed gate step")
    for mode in ("Release", "Debug"):
        log = (gate / (mode + "-ctest.log")).read_text()
        if (f"100% tests passed, 0 tests failed out of {total}" not in log or
                re.search(r"\*\*\*(?:Skipped|Not Run)|\(Disabled\)", log)):
            raise ValueError(f"Incomplete {mode} test inventory")
    packages = read(gate / "mcpguard.spdx.json")["packages"]
    project, = [row for row in packages if row["SPDXID"] == "SPDXRef-MCPGuard"]
    if {"algorithm": "SHA256", "checksumValue": manifest["gateway_sha256"]} not in project["checksums"]:
        raise ValueError("SBOM belongs to a different binary")
    for package in read(gate / "installed-packages.json").values():
        if hashes.get(package["copyright"]) != package["copyright_sha256"]:
            raise ValueError("Missing or changed package notice")


def artifacts(root):
    results = root / "results"
    guard = results / "l0-corrected-supervisor-20261213-r2"
    gate = results / "l0-corrected-gate-20261213"
    if not (guard / "exit.txt").is_file() or (guard / "exit.txt").read_text().strip() != "0":
        raise ValueError("The single 2.3 release supervisor has no successful exit")
    inputs = results / "l0-corrected-inputs-20261213"
    metadata = read(inputs / "inputs.json")
    work = Path((inputs / "stage.txt").read_text().strip())
    source, inventory, web, binary, expected = candidate_inputs(root, work, inputs)
    installed = work / "test-install/bin/mcpguard"
    manifest = read(gate / "manifest.json")
    if (manifest["gateway_sha256"] != expected or manifest["installed_sha256"] != sha(installed)
            or manifest["source_manifest"] != sha(inventory)):
        raise ValueError("Installed, Release or source identity changed")
    total = metadata["inherited_test_count"] + len(metadata["additional_tests"])
    require_checks(gate, manifest, total)
    state = read(guard / "plan.json")
    if read(gate / "long-window-receipts.json") != prereqs(root, state):
        raise ValueError("Gate receipts and long-window supervisor evidence differ")
    files = {"bin/mcpguard": binary, "source/SOURCE.sha256": inventory, "release/manifest.json": gate / "manifest.json"}
    for _, path in sums(inventory):
        files["source/" + path.as_posix()] = source / path
    for path in manifest["sha256"]:
        files["release/" + path] = gate / path
    for folder, prefix in ((work / "test-install", "installed"), (web / "dist", "web-admin/dist")):
        for path in collect(folder):
            files[prefix + "/" + path.relative_to(folder).as_posix()] = path
    frozen = Path((results / "v23-s11-cancel-freeze-20261212/source.txt").read_text().strip())
    for index in ("source.sha256", "binary.sha256"):
        checksums = results / "v23-s11-cancel-freeze-20261212" / index
        files["frozen-window/" + index] = checksums
        for wanted, relative in sums(checksums):
            if relative.is_absolute() or ".." in relative.parts or sha(frozen / relative) != wanted:
                raise ValueError("Long-window frozen identity changed")
            files["frozen-window/" + relative.as_posix()] = frozen / relative
    reports = {}
    for run in [*state["running_experiments"], state["queued_successor"]]:
        raw = root / (run.get("evidence_if_started") or str(Path(run["checkpoint"]).parent))
        proof = read(raw / "manifest.json")
        check_hashes(raw, proof["sha256"])
        reports[raw.name] = {"gateway_sha256": proof["gateway_sha256"], "counts": read(raw / "report.json")["counts"]}
        for name in ("manifest.json", *proof["sha256"]):
            files[f"windows/{raw.name}/{name}"] = raw / name
        for path in collect(root / run["supervisor"]):
            files[path.relative_to(root).as_posix()] = path
    for folder in (inputs, guard, results / "l0-final-gate-20261213", results / "l0-final-inputs-20261213",
                   results / "l0-full-window-20261213-r2",
                   results / "l0-full-window-asan-20261213-r2"):
        for path in collect(folder):
            files[path.relative_to(root).as_posix()] = path
    for name in ("docs/protocol.md", "docs/v2.3-invariants.md", "docs/v2.3-progress.md", "docs/long-horizon-progress.md",
                 "docs/v2.3-release.md", "results/l6-control-web-20261213/manifest.json",
                 "results/v23-s11-sbom-20261212/official-spdx-2.3-schema.json"):
        files[name] = root / name
    files["START_HERE.md"] = root / "docs/v2.3-release.md"
    files["results/l0-corrected-gate-20261213/manifest.json"] = gate / "manifest.json"
    for name in ("package_v23_release.py", "long_window_status.py", "l0_release_gate.py", "package_v23_acceptance.py"):
        files["release-tools/tools/" + name] = root / "tools" / name
    return files, {"version": "2.3", "release_sha256": expected, "installed_sha256": sha(installed),
                   "source_sha256": sha(inventory), "tests_per_build": total, "long_windows": reports}


def write_archive(files, report, destination):
    if destination.exists():
        raise FileExistsError(destination)
    part = destination.with_suffix(".zip.part")
    summary = json.dumps(report, indent=2).encode()
    hashes = {"RELEASE.json": sha256(summary).hexdigest()}
    with ZipFile(part, "x", compression=ZIP_DEFLATED, compresslevel=4) as archive:
        archive.writestr("RELEASE.json", summary)
        for name, path in sorted(files.items()):
            if (name in hashes or name == "SHA256SUMS" or Path(name).is_absolute() or ".." in Path(name).parts or
                    path.is_symlink() or path.name == ".env" or path.suffix in {".key", ".p12", ".pfx"}):
                raise ValueError(f"Invalid release entry: {name}")
            hashes[name] = sha(path)
            archive.write(path, name)
        archive.writestr("SHA256SUMS", "".join(f"{digest}  {name}\n" for name, digest in hashes.items()))
    with ZipFile(part) as archive:
        if len(archive.namelist()) != len(hashes) + 1 or archive.testzip():
            raise ValueError("Release archive failed CRC or inventory validation")
        for name, expected in hashes.items():
            with archive.open(name) as stream:
                if file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Archive content mismatch: {name}")
    destination.hardlink_to(part)
    part.unlink()
    return {"files": len(hashes), "bytes": destination.stat().st_size, "sha256": sha(destination)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    sources, summary = artifacts(ROOT)
    print(json.dumps(write_archive(sources, summary, args.destination)))
