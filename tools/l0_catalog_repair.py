"""Derive only the catalog-scope correction from the frozen 2.3 gate inputs."""
from hashlib import file_digest
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BEFORE = b"    if (branch->from_cache) {"
AFTER = b"    if (branch->from_cache || !branch->owner->routing->registry) {"


def digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def prepare():
    prior = ROOT / "results/l0-final-inputs-20261213"
    out = ROOT / "results/l0-corrected-inputs-20261213"
    old = Path((prior / "stage.txt").read_text().strip())
    metadata = json.loads((prior / "inputs.json").read_bytes())
    inventory = old / "source.sha256"
    if digest(inventory) != metadata["candidate_source_manifest"]:
        raise ValueError("Changed baseline inventory")
    patch = ROOT / "tools/l0_maintenance.patch"
    if (prior / "l0_maintenance.patch").read_bytes().replace(b"+" + BEFORE, b"+" + AFTER) != patch.read_bytes():
        raise ValueError("Correction includes changes outside the catalog guard")
    out.mkdir()
    stage = Path(tempfile.mkdtemp(prefix="l0-ttl-", dir=old.parent.parent)) / "candidate"
    candidate = stage / "source"
    candidate.mkdir(parents=True)
    verified = {}
    for line in inventory.read_text().splitlines():
        expected, name = line.split("  ", 1)
        src = old / "source" / name
        if src.is_symlink() or not src.resolve().is_relative_to(old / "source") or digest(src) != expected:
            raise ValueError(f"Changed source: {name}")
        target = candidate / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name == "src/net/proxy.c":
            body = src.read_bytes()
            if body.count(BEFORE) != 1:
                raise ValueError("Ambiguous correction")
            target.write_bytes(body.replace(BEFORE, AFTER))
            delta = subprocess.run(["diff", "-u", src, target], capture_output=True)
            if delta.returncode != 1:
                raise ValueError("No source correction")
            (out / "change.diff").write_bytes(delta.stdout)
        else:
            shutil.copyfile(src, target)
            if digest(target) != expected:
                raise ValueError(f"Copied source changed: {name}")
        verified[name] = digest(target)
    if len(verified) != metadata["files"]:
        raise ValueError("Unexpected file count")
    updated = stage / "source.sha256"
    updated.write_text("".join(f"{h}  {n}\n" for n, h in verified.items()))
    for path in (patch, prior / "l0_export_init.patch", prior / "l0_release_candidate.py", updated, Path(__file__)):
        shutil.copyfile(path, out / path.name)
    metadata.update(prior_source_manifest=metadata["candidate_source_manifest"],
                    candidate_source_manifest=digest(updated), maintenance_patch_sha256=digest(patch),
                    repair_script_sha256=digest(Path(__file__)), source=str(candidate))
    (out / "stage.txt").write_text(str(stage) + "\n")
    (out / "inputs.json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(stage)


if __name__ == "__main__":
    prepare()
