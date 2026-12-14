"""Local 2.4 ZIPs. Byte-preserving source export from the Git index, plus separate private tiers."""
import argparse
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
import json
import shutil
import subprocess
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED


BASE = Path(__file__).resolve().parents[1]
SUMS = "SHA256SUMS"
RELEASE = "MCPGuard-2.4"
CANDIDATE = "0b139d254eb41e606eb381405d78f47c4b37f71801f28375942dcffc7706449d"


def require(value, what):
    if not value:
        raise ValueError(what)


def digest(p):
    with p.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def namesafe(name):
    path = PurePosixPath(name)
    require(name and not path.is_absolute() and path.as_posix() == name and ".." not in path.parts
            and not any(c in name for c in "\\:\r\n\t\0") and ".git" not in path.parts, name)


def manifest(hashes):
    return "".join(f"{h}  {n}\n" for n, h in sorted(hashes.items())).encode()


def verify(path):
    entries = {}
    with ZipFile(path) as archive:
        names = archive.namelist()
        require(len(set(x.casefold() for x in names)) == len(names) and SUMS in names, "manifest or duplicates")
        for info in archive.infolist():
            namesafe(info.filename)
            require(info.external_attr >> 16 in (0o100644, 0o100755), "nonregular member")
            if info.filename != SUMS:
                with archive.open(info) as f:
                    entries[info.filename] = file_digest(f, "sha256").hexdigest()
        require(manifest(entries) == archive.read(SUMS), "member digest mismatch")
    return {"name": path.name, "sha256": digest(path), "bytes": path.stat().st_size, "payload_files": len(entries)}


def save(output, files):
    hashes = {}
    seen = {SUMS.casefold()}
    with ZipFile(output, "x") as archive:
        def write(name, data, executable=False):
            entry = ZipInfo(name, (2026, 12, 14, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (0o100755 if executable else 0o100644) << 16
            entry.compress_type = ZIP_STORED if name.endswith(".zip") else ZIP_DEFLATED
            with archive.open(entry, "w") as f:
                if isinstance(data, bytes):
                    f.write(data)
                else:
                    with data.open("rb") as stream:
                        shutil.copyfileobj(stream, f, length=1024 * 1024)
        for name, data, executable in files:
            namesafe(name)
            require(name.casefold() not in seen, name)
            seen.add(name.casefold())
            if not isinstance(data, bytes):
                require(data.is_file() and not data.is_symlink(), data)
            hashes[name] = sha256(data).hexdigest() if isinstance(data, bytes) else digest(data)
            write(name, data, executable)
        require(hashes, "empty tier")
        write(SUMS, manifest(hashes))
    info = verify(output)
    with output.with_suffix(".zip.sha256").open("xb") as f:
        f.write(manifest({output.name: info["sha256"]}))
    print(json.dumps(info))


def staged():
    records = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=BASE)
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=BASE, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc:
        try:
            for record in records.split(b"\0"):
                if not record:
                    continue
                fields, name = record.decode().split("\t", 1)
                mode, oid, stage = fields.split()
                namesafe(name)
                require(stage == "0" and mode in ("100644", "100755"), name)
                proc.stdin.write(oid.encode() + b"\n")
                proc.stdin.flush()
                actual, kind, size = proc.stdout.readline().split()
                require(actual.decode() == oid and kind == b"blob", name)
                data = proc.stdout.read(int(size))
                require(len(data) == int(size) and proc.stdout.read(1) == b"\n", name)
                yield name, data, mode == "100755"
        finally:
            proc.stdin.close()
        require(proc.wait() == 0, "git cat-file")


def sources(update):
    hashes = {}
    sums = None
    for name, data, executable in staged():
        if name == SUMS:
            sums = data
        else:
            hashes[name] = sha256(data).hexdigest()
            yield name, data, executable
    require({"NEXT_TASK.json", "START_HERE.md", "CMakeLists.txt", "tools/r10_replay.py"} <= hashes.keys(),
            "incomplete source")
    if update:
        (BASE / SUMS).write_bytes(manifest(hashes))
        print(len(hashes), "staged blobs")
    else:
        require(sums == manifest(hashes), "index changed after SHA256SUMS")


def tree(directory, prefix):
    require(directory.is_dir() and not directory.is_symlink(), directory)
    for item in sorted(directory.rglob("*")):
        require(not item.is_symlink(), item)
        if item.is_file():
            name = item.relative_to(directory)
            require("__pycache__" not in name.parts and item.suffix not in (".key", ".pem", ".sqlite", ".pyc")
                    and item.name != ".env", item)
            yield prefix + "/" + name.as_posix(), item, item.name == "mcpguard"


def build(gate, web):
    from tools.r10_check import evidence
    require(__debug__, "assertions required")
    report = evidence(gate, web)
    work = Path((gate / "stage.txt").read_text().strip())
    yield "checks.json", json.dumps(report, indent=2).encode() + b"\n", False
    for line in (gate / "binaries.sha256").read_text().splitlines():
        h, name = line.split("  ", 1)
        require(digest(work / name) == h, name)
    require(digest(work / "Release/mcpguard") == CANDIDATE, "wrong candidate")
    for label in ("Debug", "Release"):
        yield label + "/mcpguard", work / label / "mcpguard", True
    yield from tree(work / "installed", "installed")
    yield from tree(web / "dist", "web-admin/dist")
    for name in ("steps.json", "node.log", "npm.log", "install.log", "test.log", "build.log"):
        yield "web-admin/" + name, web / name, False
    yield from tree(gate, "qualification")
    yield "web-admin/manifest.json", web / "manifest.json", False
    yield "INSTALL.md", BASE / "docs/r10-install.md", False


def raw(capture):
    summary = json.loads((BASE / "results/r9-formal-20261214/prefix.json").read_bytes())
    require(summary["scope"] == "checkpoint_prefix_only" and not summary["endurance_verified"],
            "operator-stop scope required")
    for group in ("r3-triplets-20261214", "r4-formal-20261214"):
        yield from tree(BASE / "results" / group, "results/" + group)
    for name, h in summary["sha256"].items():
        require(PurePosixPath(name).name == name and digest(capture / name) == h, name)
        yield "results/r9-formal-20261214/capture/" + name, capture / name, False


def bundle(folder):
    records = []
    expected = json.loads((BASE / "results/r10-release-20261214/manifest.json").read_bytes())
    for suffix in ("source", "WSL2", "raw"):
        path = folder / f"{RELEASE}-{suffix}.zip"
        info = verify(path)
        if suffix != "source":
            require(info == expected["artifacts"][suffix], "different " + suffix + " archive")
        records.append(info)
        yield path.name, path, False
    yield "RELEASE.json", json.dumps({**expected, "archives": records}, indent=2).encode() + b"\n", False
    yield "START_HERE.md", BASE / "docs/r10-unpack.md", False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True, dest="action")
    sub.add_parser("sums")
    sub.add_parser("source").add_argument("output", type=Path)
    build_cli = sub.add_parser("build")
    for field in ("output", "gate", "web"):
        build_cli.add_argument(field, type=Path)
    raw_cli = sub.add_parser("raw")
    for field in ("output", "capture"):
        raw_cli.add_argument(field, type=Path)
    sub.add_parser("bundle").add_argument("output", type=Path)
    sub.add_parser("verify").add_argument("archive", type=Path)
    options = parser.parse_args()
    if options.action == "sums":
        for _ in sources(True):
            pass
    elif options.action == "source":
        save(options.output, sources(False))
    elif options.action == "build":
        save(options.output, build(options.gate, options.web))
    elif options.action == "raw":
        save(options.output, raw(options.capture))
    elif options.action == "bundle":
        save(options.output, bundle(options.output.parent))
    else:
        print(json.dumps(verify(options.archive)))
