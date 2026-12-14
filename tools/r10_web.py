"""Build the frozen web sources in an empty temporary directory using cached npm packages."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


def hashes(root):
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not {"node_modules", "dist", ".git"}.intersection(p.relative_to(root).parts):
            with p.open("rb") as stream:
                files[p.relative_to(root).as_posix()] = file_digest(stream, "sha256").hexdigest()
    return files


def build(output):
    root = Path(__file__).resolve().parents[1] / "web-admin"
    output.mkdir()
    inputs = hashes(root)
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm or not shutil.which("node"):
        raise RuntimeError("Node and npm required")
    with tempfile.TemporaryDirectory(prefix="mcpguard-r10-web-") as temp:
        work = Path(temp)
        for name in inputs:
            (work / name).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(root / name, work / name)
        steps = {}
        for key, command in (("node", ["node", "--version"]), ("npm", [npm, "--version"]),
                             ("install", [npm, "ci", "--offline", "--no-audit", "--no-fund"]),
                             ("test", [npm, "test"]), ("build", [npm, "run", "build"])):
            with (output / (key + ".log")).open("xb") as log:
                result = subprocess.run(command, cwd=work, stdout=log, stderr=subprocess.STDOUT, timeout=240)
            steps[key] = {"command": command, "exit": result.returncode}
            (output / "steps.json").write_text(json.dumps(steps, indent=2) + "\n")
            result.check_returncode()
        if inputs != hashes(root) or inputs != hashes(work):
            raise ValueError("Web sources changed")
        shutil.copytree(work / "dist", output / "dist")
    dist = hashes(output / "dist")
    if "index.html" not in dist or not any(n.endswith(".js") for n in dist):
        raise ValueError("Missing web assets")
    (output / "manifest.json").write_text(json.dumps({"inputs": inputs, "dist": dist}, indent=2) + "\n")
    print(len(inputs), "source files;", len(dist), "web assets")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    build(cli.parse_args().output.resolve())
