"""Create and verify a release ZIP with source, a built console and named evidence."""
import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ("agents", "configs", "deploy", "docs", "include", "network_lab", "servers", "src", "tests", "tools", "web-admin")
RECORDS = ("pilot", "addendum", "local-model", "model-scope", "paired-analysis", "diagnosis-holdout",
           "diagnosis-holdout-startup-failure", "diagnosis-trace-replay", "natural-transport", "compound-transport",
           "link-observations", "diagnosis-coverage", "otlp-backoff", "soak-recovery-5m", "soak-recovery-15m", "soak-recovery-30m",
           "pin-contention", "pin-worker-timing", "sustained-lock", "circuit-sensitivity", "multi-stream", "multi-stream-probe-failure",
           "local-model-workflow", "soak-series",
           "demo-verified", "release-demo", "upgrade-regression")
IGNORED = {"__pycache__", "node_modules", "dist", "build", ".venv", ".git"}
SOURCE_SUFFIXES = {".c", ".h", ".json", ".py", ".md", ".mjs", ".sh", ".ts", ".tsx", ".css", ".html", ".yaml", ".yml", ".mk"}
START = """# MCPGuard 2.0 continuation and local release

Read `docs/v2-progress.md` from the bottom and `docs/v2-acceptance.md` for the latest evidence.
`docs/v2-delivery.md` contains the course report and running instructions. On an Ubuntu WSL2
host with the listed C build dependencies, `make demo-v2` starts the local system. The
verified web bundle is included. Use `make demo-v2-check` to exercise the real HTTP demo.

Reuse verified history. New work belongs in the existing source with targeted tests and new
result directories. The ZIP contains the named local 2.0 evidence, the source and the built
console. Private state, real credentials, model weights, system libraries and historical
binaries stay on their source systems. Fresh cloud acceptance requires an approved endpoint.
"""


def files(root):
    def beneath(directory, suffixes):
        return [p for p in directory.rglob("*") if p.is_file() and p.suffix in suffixes and
                not IGNORED.intersection(p.relative_to(directory).parts)]

    listed = [root / name for name in ("README.md", "Makefile", "CMakeLists.txt", ".gitignore", ".gitattributes", ".env.example")]
    listed.extend(root / "web-admin/dist" / path for path in ("index.html", "assets/main.js", "assets/main.css"))
    for folder in SOURCE:
        listed.extend(beneath(root / folder, SOURCE_SUFFIXES))
    listed.extend(beneath(root / "docs/licenses", {".txt"}))
    for name in RECORDS:
        directory = root / "results" / f"v2-{name}-20261203"
        if directory.is_dir():
            listed.extend(beneath(directory, {".json", ".jsonl", ".csv", ".md", ".log"}))
    return sorted(set(listed))


def package(target):
    contents = {"START-HERE.md": START.encode("utf-8")}
    for path in files(ROOT):
        if path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"Invalid release path {path}")
        contents[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    with ZipFile(target, "x", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
        archive.writestr("SHA256SUMS.txt", "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())))
    with ZipFile(target) as archive:
        if archive.testzip() is not None or set(archive.namelist()) != set(digests) | {"SHA256SUMS.txt"}:
            raise RuntimeError("Release ZIP integrity check failed")
        for name, digest in digests.items():
            if hashlib.sha256(archive.read(name)).hexdigest() != digest:
                raise RuntimeError(f"Release ZIP digest mismatch {name}")
    print(f"Verified {len(digests)} payload files and {target.stat().st_size} ZIP bytes")
    with target.open("rb") as source:
        print(hashlib.file_digest(source, "sha256").hexdigest())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("target", type=Path)
    args = cli.parse_args()
    package(args.target.resolve())
