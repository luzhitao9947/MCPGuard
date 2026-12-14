"""Package a verified MCPGuard snapshot and capture the live checkpoint once."""
import argparse
import json
import os
from hashlib import file_digest, sha256
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
FREEZES = {"30m": "v23-s11-freeze-20261212", "60m": "v23-s11-stream-freeze-20261212",
           "4h": "v23-s11-cancel-freeze-20261212"}
EXTRA_RESULTS = ("v23-s11-30m-supervisor-20261212", "v23-s11-stream-supervisor-20261212",
                 "v23-s11-catalog-ablation-20261212-r2", "v23-s11-late-permit-asan-20261212",
                 "v23-s8-matrix-asan-20261212", "v23-s9-http2-asan-20261212", "v23-s11-static-20261212")
PROJECT_DIRS = ("src", "include", "agents", "servers", "tests", "tools", "configs", "deploy", "network_lab", "web-admin")
ROOT_FILES = ("README.md", "NEXT_TASK.json", "CMakeLists.txt", "Makefile", ".env.example", ".gitattributes", ".gitignore")
SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".venv", ".pytest_cache", "dist", "build"}


def collect(directory):
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    for folder, dirs, files in os.walk(directory):
        dirs[:] = sorted(set(dirs) - SKIP_DIRS)
        for name in sorted(files):
            path = Path(folder) / name
            if path.is_symlink() or name == ".env" or path.suffix in {".pyc", ".key", ".p12", ".pfx"}:
                continue
            if path.suffix == ".pem" and b"PRIVATE KEY" in path.read_bytes():
                continue
            yield path


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def sums(path):
    for line in path.read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        yield expected, Path(name)


def build(output):
    names = {}
    for name in ROOT_FILES:
        names[name] = ROOT / name
        names[f"source/{name}"] = ROOT / name
    for folder in PROJECT_DIRS:
        for path in collect(ROOT / folder):
            names[f"source/{path.relative_to(ROOT).as_posix()}"] = path
    for path in collect(ROOT / "docs"):
        names[path.relative_to(ROOT).as_posix()] = path
    names["START_HERE.md"] = ROOT / "docs/v2.3-acceptance-snapshot.md"

    state = json.loads((ROOT / "NEXT_TASK.json").read_text(encoding="utf-8"))
    live_path = Path(state.get("active_checkpoint", "results/v23-s11-cancel-4h-20261212/checkpoint.json"))
    supervisor = Path(state.get("active_supervisor", "results/v23-s11-cancel-supervisor-20261212"))
    if (live_path.parent.parent != Path("results") or live_path.name != "checkpoint.json" or
            supervisor.parent != Path("results") or ".." in live_path.parts or ".." in supervisor.parts):
        raise ValueError("Invalid active experiment paths")
    result_dirs = {Path(name).parent for name in state["evidence_paths"]} - {live_path.parent, supervisor}
    result_dirs |= {Path("results") / name for name in EXTRA_RESULTS}
    for folder in sorted(result_dirs):
        for path in collect(ROOT / folder):
            names[path.relative_to(ROOT).as_posix()] = path
    for name in ("run.sh", "start.txt", "source-verify.log", "observed-growth.json"):
        relative = supervisor / name
        if (ROOT / relative).is_file():
            names[relative.as_posix()] = ROOT / relative

    for label, folder in FREEZES.items():
        trace = ROOT / "results" / folder
        source = Path((trace / "source.txt").read_text(encoding="utf-8").strip())
        for checksum in ("source.sha256", "binary.sha256"):
            names[f"frozen/{label}/{checksum}"] = trace / checksum
            for expected, relative in sums(trace / checksum):
                path = source / relative
                if relative.is_absolute() or ".." in relative.parts or digest(path) != expected:
                    raise ValueError(f"Frozen {label} artifact mismatch: {relative}")
                names[f"frozen/{label}/{relative.as_posix()}"] = path

    with (ROOT / live_path).open("rb") as stream:
        live = stream.read()
    json.loads(live)
    if output.exists():
        raise FileExistsError(output)
    temporary = output.with_suffix(".zip.part")
    packed = {}
    with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, path in sorted(names.items()):
            packed[name] = digest(path)
            archive.write(path, name)
        packed[live_path.as_posix()] = sha256(live).hexdigest()
        archive.writestr(live_path.as_posix(), live)
        archive.writestr("SHA256SUMS", "".join(f"{value}  {name}\n" for name, value in sorted(packed.items())))

    with zipfile.ZipFile(temporary) as archive:
        failure = archive.testzip()
        if failure:
            raise ValueError(f"ZIP CRC check failed for {failure}")
        for name, expected in packed.items():
            with archive.open(name) as stream:
                if file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"ZIP SHA-256 check failed for {name}")
    temporary.rename(output)
    print(f"{len(packed)} files verified, {output.stat().st_size} bytes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output.resolve())
