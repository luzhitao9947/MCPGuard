"""Validate and preserve independently generated MCPGuard 2.0 pilot evidence."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil


TRIALS = ("stream", "resilience", "security", "performance", "operations")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def trial_files(directory):
    manifest = directory / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    expected = {**data.get("data_sha256", {}), **data.get("config_sha256", {})}
    if not data.get("data_sha256"):
        raise ValueError(f"No experiment hashes in {directory}")
    for name, fingerprint in expected.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in (".", ".."):
            raise ValueError("Invalid artifact filename")
        path = directory / name
        if not path.is_file() or path.is_symlink() or sha(path) != fingerprint:
            raise ValueError(f"Artifact mismatch: {path}")
    return {**expected, "manifest.json": sha(manifest)}


def diagnosis_files(directory):
    filenames = ["observed.json", "truth.json", "report.json", *[f"predictions-O{i}.json" for i in (1, 2, 3)]]
    truth = json.loads((directory / "truth.json").read_text(encoding="utf-8"))
    observations = json.loads((directory / "observed.json").read_text(encoding="utf-8"))
    if sorted(row["case"] for row in truth) != sorted(row["case"] for row in observations):
        raise ValueError("Diagnosis records and truth differ")
    if any(set(item) - {"case", "http", "trace", "metrics", "network"} for item in observations):
        raise ValueError("Unrecognized diagnosis observation field")
    filenames.extend(sorted(path.name for path in directory.glob("*.jsonl")))
    return {name: sha(directory / name) for name in filenames}


def archive(sources, diagnosis, output):
    inventories = {name: trial_files(source) for name, source in sources.items()}
    inventories["diagnosis"] = diagnosis_files(diagnosis)
    return publish({**sources, "diagnosis": diagnosis}, inventories, output)


def publish(sources, inventories, output):
    output.mkdir()
    artifacts = {}
    for name, inventory in inventories.items():
        target = output / name
        target.mkdir()
        for filename, expected in inventory.items():
            destination = target / filename
            shutil.copyfile(sources[name] / filename, destination)
            if sha(destination) != expected:
                raise ValueError(f"Artifact changed while copying: {filename}")
            artifacts[f"{name}/{filename}"] = expected
    summary = {"source_directories": {name: str(path) for name, path in sources.items()}, "sha256": artifacts}
    (output / "INDEX.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return len(artifacts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (*TRIALS, "diagnosis", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    sources = {name: getattr(args, name).resolve(strict=True) for name in TRIALS}
    print(json.dumps({"verified_files": archive(sources, args.diagnosis.resolve(strict=True), args.output)}))
