"""Check R10 native receipts, sanitizer coverage, installation and dependency inventories."""
from hashlib import sha256
import json
from pathlib import Path
import re
import argparse
import subprocess

from tools.r10_accounting_check import check
from tools.r10_replay import CANDIDATE, read


RECHECK_COMMIT = "cb63c3ef919958a5c23c7a41351daf8365346221"


def verify_recheck_source(recheck, source_root):
    expected, name = (recheck / "test.sha256").read_text().strip().split("  ", 1)
    assert name == "tests/integration/l3_spool_stages.py"
    root = Path(__file__).resolve().parents[1]
    if source_root is not None:
        data = (source_root / name).read_bytes()
    elif (root / ".git").exists():
        # Check the exact historical blob even if the current branch has changed the test.
        try:
            data = subprocess.check_output(["git", "cat-file", "blob", f"{RECHECK_COMMIT}:{name}"],
                                           cwd=root, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Missing R10 commit. Use --source-root with the 2.4 source ZIP.") from exc
    else:
        data = (root / name).read_bytes()
    if sha256(data).hexdigest() != expected:
        raise ValueError("R10 replay script mismatch. Use --source-root with the 2.4 source ZIP.")


def evidence(d, web, source_root=None):
    def log(name):
        return (d / (name + ".log")).read_text(encoding="utf8")
    steps = [r.split("\t") for r in (d / "steps.tsv").read_text().splitlines()]
    required = {"install", "installation", "web", "legacy", "s9_downstream_pagination",
                "p7_subscriptions", "p3_mrtr_registry", "installed-admission", "installed-wire"}
    required.update(f"{mode}-{step}" for mode in ("Release", "Debug")
                    for step in ("configure", "build", "tests", "finish"))
    required.update(f"{mode}-{step}" for mode in ("Release", "installed") for step in ("inventory", "spdx"))
    assert len(steps) == len(required) and {s for s, _ in steps} == required
    initial_failures = {s: rc for s, rc in steps if rc != "0"}
    assert set(initial_failures) <= {"Release-tests", "Debug-tests"}
    assert (d / "exit.txt").read_text().strip() == str(int(bool(initial_failures))) and (d / "finished.txt").is_file()
    binaries = {name: h for h, name in (line.split("  ") for line in (d / "binaries.sha256").read_text().splitlines())}
    assert len(set(binaries.values())) == 3 and binaries["Release/mcpguard"] == CANDIDATE
    report = {"binaries": binaries, "tests": {}, "writer_lock": {}, "dependencies": {},
              "first_run_nonzero": initial_failures, "qualified_after_data_recheck": []}
    recheck = d / "replay-recheck"
    if recheck.exists():
        verify_recheck_source(recheck, source_root)
    paths = []
    for mode in ("Release", "Debug"):
        results = log(mode + "-tests")
        passed = re.findall(r"Test\s+#\d+:\s+(\S+)\s+\.+\s+Passed", results)
        original_count = len(passed)
        if recheck.exists():
            assert (recheck / "exit.txt").read_text().strip() == "0"
            replay_log = (recheck / (mode + ".log")).read_text()
            assert "100% tests passed, 0 tests failed out of 1" in replay_log
            assert "l3.spool_stages" in replay_log
            observed = json.loads(next(s.split(": ", 1)[1] for s in replay_log.splitlines() if s.startswith("31: {")))
            assert observed["gateway_sha256"] == binaries[mode + "/mcpguard"]
            assert observed["partial_replay_groups"] == 3 and observed["spans"] == observed["unique_spans"] == 32
            if "l3.spool_stages" not in passed:
                assert mode == "Debug" and "31 - l3.spool_stages (Failed)" in results
                assert 'assert resumed[PREFIX + "replayed_groups_total"] == 3' in results
                report["qualified_after_data_recheck"].append(mode + "/l3.spool_stages")
                passed.append("l3.spool_stages")
        report.setdefault("initial_passed", {})[mode] = original_count
        if mode + "-tests" in initial_failures:
            # The Python-only R5 relay test reads preserved captures outside the CMake source freeze.
            # Accept only this precise missing-data error, with a separately configured CTest receipt.
            assert initial_failures[mode + "-tests"] == "8" and len(passed) == 121
            assert f"{122-original_count} tests failed out of 122" in results and "39 - r5.sampling (Failed)" in results
            assert "FileNotFoundError: [Errno 2]" in results and "/results/r5-validation-20261214/source/manifest.json" in results
            assert "FAILED (errors=1)" in results and "r5.sampling" not in passed
            supplemental = d / "fixture-recheck"
            assert (supplemental / "exit.txt").read_text().strip() == "0"
            supplemental_log = (supplemental / (mode + ".log")).read_text()
            assert "100% tests passed, 0 tests failed out of 1" in supplemental_log and "Ran 16 tests" in supplemental_log
            assert "test_real_source_and_fabricated_receipt" in supplemental_log and "r5.sampling" in supplemental_log
            lines = (supplemental / "check.log").read_text().splitlines()
            for source in (d / "source.sha256", supplemental / "fixture.sha256"):
                hashes = source.read_text().splitlines()
                assert hashes and all(line.split("  ", 1)[1] + ": OK" in lines for line in hashes)
            passed.append("r5.sampling")
            report["qualified_after_data_recheck"].append(mode + "/r5.sampling")
        else:
            assert "100% tests passed, 0 tests failed out of 122" in results
        assert len(set(passed)) == len(passed) == 122
        assert {"p5.upstream_bearer", "r2.staging", "r2.accounting", "r3.adaptive_admission",
                "r4.wire_budget", "r5.sampling", "r7.attribution", "r8.scoring"} <= set(passed)
        flags = (d / (mode + "-flags.txt")).read_text()
        assert "-std=c11" in flags and ("-fsanitize=address,undefined" in flags) == (mode == "Debug")
        report["tests"][mode] = len(passed)
        paths.append(set(passed))
        for export in ("sync", "async"):
            for locked in (False, True):
                name = export + ("-locked" if locked else "-control")
                row = read(d / (mode + "-finish") / (name + ".json"))
                network = check(row, row["stopped"])
                storage = network["sqlite"]
                assert storage["status"] == ("UNSETTLED" if locked else "NO_OPEN_ROWS")
                assert network["network"]["confirmed"] == 4 and network["network"]["critical_confirmed_range"] == [3, 3]
                resumed = check(row["restart_metrics"], row["restarted"])
                assert resumed["sqlite"]["status"] == "NO_OPEN_ROWS"
                assert resumed["network"]["recovered_unknown"] == (4 if locked else 0)
                report["writer_lock"][mode + "-" + name] = dict(acknowledged=4, stopped=storage,
                    recovered_unknown=resumed["network"]["recovered_unknown"])
    assert paths[0] == paths[1]
    installed = json.loads(log("installation").splitlines()[-1])
    assert installed["binary_sha256"] == binaries["installed/bin/mcpguard"] and installed["terminal"] == "SUCCEEDED"
    assert set(installed["workflow"].values()) == {200} and installed["reader_submit"] == 403
    assert json.loads(log("s9_downstream_pagination").splitlines()[-1])["gateway_sha256"] == installed["binary_sha256"]
    assert "stateless=True" in log("legacy") and "stateless=False" in log("legacy")
    assert "same-origin management passed" in log("web")
    for case in ("p7_subscriptions", "p3_mrtr_registry"):
        report[case] = json.loads(log(case).splitlines()[-1])
        assert report[case]["sdk"] == "2.0.0"
    report["installation"] = installed
    for mode, name in (("installed", "installed/bin/mcpguard"), ("Release", "Release/mcpguard")):
        folder = d / (mode + "-sbom")
        spdx = read(folder / "mcpguard.spdx.json")
        packages = read(folder / "installed-packages.json")
        main, *dependencies = spdx["packages"]
        assert spdx["spdxVersion"] == "SPDX-2.3" and main["versionInfo"] == "2.4"
        assert main["checksums"] == [{"algorithm": "SHA256", "checksumValue": binaries[name]}]
        assert packages and len(dependencies) == len(packages)
        for (owner, item), package in zip(sorted(packages.items()), dependencies, strict=True):
            assert owner in {package["name"], package["name"] + ":" + item["architecture"]}
            assert item["version"] == package["versionInfo"]
            assert package["comment"] == f"Ubuntu {item['architecture']} package. Installed notice: {item['copyright']}"
            assert sha256((folder / item["copyright"]).read_bytes()).hexdigest() == item["copyright_sha256"]
        report["dependencies"][mode] = len(packages)
    assert all(s["exit"] == 0 for s in read(web / "steps.json").values())
    testlog = (web / "test.log").read_text(encoding="utf-8")
    report["web_tests"] = int(re.search(r"\bpass\s+(\d+)", testlog).group(1))
    assert report["web_tests"] > 0 and re.search(r"\bfail\s+0\b", testlog)
    for path, h in read(web / "manifest.json")["dist"].items():
        assert sha256((web / "dist" / path).read_bytes()).hexdigest() == h
    return report


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gate", type=Path)
    cli.add_argument("web", type=Path)
    cli.add_argument("--source-root", type=Path, help="original extracted MCPGuard 2.4 source tree")
    args = cli.parse_args()
    print(json.dumps(evidence(args.gate, args.web, args.source_root), indent=2))
