"""Freeze the tested research build and its two Release test reports without rewriting either."""
from hashlib import file_digest
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from tools.l10_snapshot import check_archive
from tools.package_v23_acceptance import collect, digest, sums

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "results/l10-research-gate-20261213"


def passed(log):
    return set(re.findall(r"Test\s+#\d+: ([\w.]+) \.{2,}\s+Passed", log))


def assess(gate):
    result = dict(line.split("\t") for line in (gate / "steps.tsv").read_text().splitlines())
    if (gate / "resume-exit.txt").read_text().strip() != "0" or (gate / "exit.txt").read_text().strip() != "8":
        raise ValueError("Original and resumed gate exit receipts do not match")
    required = {"Release-configure", "Release-build", "Release-tests", "Release-bearer-ctest",
                "Debug-configure", "Debug-build", "Debug-tests", "install", "installation", "web",
                "legacy", "s9_downstream_pagination", "p7_subscriptions", "p3_mrtr_registry",
                "smoke", "inventory", "spdx", "source-check"}
    if result.keys() != required or any(code != ("8" if name == "Release-tests" else "0")
                                        for name, code in result.items()):
        raise ValueError("Incomplete research checks")
    initial, retest, debug = [(gate / label).read_text() for label in
                              ("Release-tests.log", "Release-bearer-ctest.log", "Debug-tests.log")]
    one, retry, second = passed(initial), passed(retest), passed(debug)
    if (len(one) != 114 or retry != {"p5.upstream_bearer"} or one | retry != second or len(second) != 115
            or "1 tests failed out of 115" not in initial or "0 tests failed out of 115" not in debug):
        raise ValueError("Test membership or result mismatch")
    diagnostic = json.loads((gate / "tls-diagnostic.json").read_bytes())["result"]
    if (diagnostic["left_rejected_after_rotation"] != 1 or diagnostic["right_rejected"]
            or diagnostic["credentials_in_trace"] or not diagnostic["reload_scope_change_rejected"]):
        raise ValueError("Unexpected TLS fixture diagnostic")
    return {"release_first_pass": len(one), "release_total": len(second), "release_retest": sorted(retry),
            "debug_first_pass": len(second), "first_tls_failure_root_cause": "undetermined"}


def capture(gate, out):
    report = assess(gate)
    work = Path((gate / "stage.txt").read_text().strip())
    for expected, name in sums(gate / "binaries.sha256"):
        if name.is_absolute() or ".." in name.parts or digest(work / name) != expected:
            raise ValueError(f"Changed executable: {name}")
    sbom = json.loads((gate / "mcpguard.spdx.json").read_bytes())
    installed = work / "installed/bin/mcpguard"
    if digest(installed) != sbom["packages"][0]["checksums"][0]["checksumValue"]:
        raise ValueError("Research inventory and install entry differ")
    out.mkdir()
    files = {Path("source") / relative: work / "source" / relative for _, relative in sums(gate / "source.sha256")}
    files.update({Path("Release/mcpguard"): work / "Release/mcpguard", Path("Debug/mcpguard"): work / "Debug/mcpguard"})
    files.update({p.relative_to(work): p for p in collect(work / "installed")})
    web = ROOT / "results/l6-control-web-20261213/dist"
    files.update({Path("web-admin/dist") / p.relative_to(web): p for p in collect(web)})
    archive = out / "research-build.zip"
    with ZipFile(archive, "x", ZIP_DEFLATED, compresslevel=3) as target:
        rows = []
        for name, path in sorted(files.items()):
            if path.is_symlink() or name.is_absolute() or ".." in name.parts:
                raise ValueError(name)
            target.write(path, name.as_posix())
            rows.append(f"{digest(path)}  {name.as_posix()}\n")
        target.writestr("SOURCE.sha256", "".join(rows))
    with ZipFile(archive) as source:
        check_archive(source, "SOURCE.sha256")
        for receipt, prefix in (("source.sha256", "source/"), ("binaries.sha256", "")):
            for expected, name in sums(gate / receipt):
                with source.open(prefix + name.as_posix()) as stream:
                    if file_digest(stream, "sha256").hexdigest() != expected:
                        raise ValueError(f"Research archive mismatched: {name}")
    report.update(scope="2.4 local research candidate", files=len(files), zip_sha256=digest(archive),
                  installed_sha256=digest(installed), release_sha256=digest(work / "Release/mcpguard"),
                  source_manifest_sha256=digest(gate / "source.sha256"))
    (out / "checks.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    print(json.dumps(capture(GATE, ROOT / "results/l10-qualified-20261213")))
