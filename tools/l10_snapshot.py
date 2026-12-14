"""Create or verify a self-contained research snapshot. No running workloads or model caches."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from tools.package_v23_acceptance import collect, PROJECT_DIRS, ROOT_FILES

ROOT = Path(__file__).resolve().parents[1]
INPUTS = "results/l10-research-inputs-20261213"
DATA = (
    "l1-paired-capacity-20261213", "l1-paired-analysis-20261213", "l1-capacity-model-20261213",
    "l10-research-gate-20261213", "l10-qualified-20261213", "l6-three-Release-20261213",
    "l2-same-work-20261213", "l3-paired-delivery-20261213", "l3-delivery-bounds-20261213",
    "l7-permit-handoff-build-20261213", "l8-role-analysis-20261213", "l8-h2-transport-build-20261213",
    "l0-io-observation-20261213", "l10-paired-inputs-20261213",
    "l1-cancel-output-20261213", "l1-phase-20261213", "l1-checkpoint-delivery-20261213",
    "l2-refresh-ttl-before-20261213", "l2-l7-late-20261213", "l2-refresh-generation-20261213",
    "l3-fallback-20261213", "l3-row-pairs-20261213", "l3-row-pairs-design-20261213",
    "l3-delivery-controls-20261213", "l3-delivery-smoke-20261213",
    "l4-metered-holdout-20261213-r2", "l4-metered-design-20261213", "l4-pareto-20261213",
    "l4-revocation-gaps-design-20261213", "l4-revocation-gaps-20261213",
    "l4-decision-sites-design-20261213", "l4-decision-sites-20261213",
    "l4-stream-gaps-design-20261213", "l4-stream-gaps-Release-20261213-tmpfs", "l4-stream-gaps-Debug-20261213-tmpfs",
    "l7-page-model-20261213", "l7-business-error-20261213", "l7-export-init-20261213",
    "l10-research-inputs-20261213", "l10-research-sbom-20261213", "l10-figures-20261213",
)


def check_archive(archive, sums):
    contents = archive.namelist()
    records = archive.read(sums).decode("utf-8").splitlines()
    expected = {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in records}
    if (len(records) != len(expected) or len(contents) != len(expected) + 1 or
            set(contents) != set(expected) | {sums} or archive.testzip()):
        raise ValueError("Archive coverage, duplicates or CRC mismatch")
    for name, digest in expected.items():
        if (not name or name.startswith("/") or ":" in name or "\\" in name or ".." in name.split("/") or
                sha256(archive.read(name)).hexdigest() != digest):
            raise ValueError(f"Invalid path or changed content: {name}")


def verify(path):
    with ZipFile(path) as archive:
        check_archive(archive, "SHA256SUMS")
        identity = json.loads(archive.read(INPUTS + "/identities.json"))
        if set(identity) != {"metered", "research", "23-control"}:
            raise ValueError("Incomplete source and binary inventory")
        for name, row in identity.items():
            binary = archive.read(INPUTS + "/mcpguard-" + name)
            source = archive.read(INPUTS + "/" + name + "-source.zip")
            if sha256(binary).hexdigest() != row["gateway_sha256"] or sha256(source).hexdigest() != row["source_zip_sha256"]:
                raise ValueError(f"Changed build: {name}")
            with ZipFile(BytesIO(source)) as snapshot:
                check_archive(snapshot, "SOURCE.sha256")
                if (sha256(snapshot.read("SOURCE.sha256")).hexdigest() != row["source_manifest_sha256"]
                        or len(snapshot.namelist()) != row["files"] + 1):
                    raise ValueError(f"Wrong build manifest: {name}")
        for directory, name in (("l3-row-pairs-20261213", "research"), ("l4-metered-holdout-20261213-r2", "metered"),
                                ("l4-decision-sites-20261213", "research")):
            prefix = f"results/{directory}/"
            manifest = json.loads(archive.read(prefix + "manifest.json"))
            if manifest["gateway_sha256"] != identity[name]["gateway_sha256"]:
                raise ValueError(f"Different measurement binary: {directory}")
            for item, expected in manifest["sha256"].items():
                if sha256(archive.read(prefix + item)).hexdigest() != expected:
                    raise ValueError(f"Measurement digest mismatch: {directory}/{item}")
        paired_files = 0
        qualified = "results/l10-qualified-20261213/"
        if qualified + "research-build.zip" in archive.namelist():
            tested = json.loads(archive.read(qualified + "checks.json"))
            build = archive.read(qualified + "research-build.zip")
            if sha256(build).hexdigest() != tested["zip_sha256"]:
                raise ValueError("Changed research build")
            with ZipFile(BytesIO(build)) as bundle:
                check_archive(bundle, "SOURCE.sha256")
                if sha256(bundle.read("installed/bin/mcpguard")).hexdigest() != tested["installed_sha256"]:
                    raise ValueError("Changed research install entry")
                paired_files += len(bundle.namelist()) - 1
        if "results/l10-paired-inputs-20261213/L1.zip" in archive.namelist():
            for tag in ("L1", "L3"):
                with ZipFile(BytesIO(archive.read("results/l10-paired-inputs-20261213/" + tag + ".zip"))) as snapshot:
                    check_archive(snapshot, "SOURCE.sha256")
                    paired_files += len(snapshot.namelist()) - 1
            for folder in ("l1-paired-capacity-20261213", "l3-paired-delivery-20261213", "l8-qwen25-role-claims-20261213"):
                prefix = "results/" + folder + "/"
                manifest = json.loads(archive.read(prefix + "manifest.json"))
                for relative, expected in manifest.get("sha256", manifest).items():
                    if sha256(archive.read(prefix + relative)).hexdigest() != expected:
                        raise ValueError(f"Changed paired or model input: {prefix}{relative}")
        count = len(archive.namelist()) - 1
    return {"scope": "research_snapshot", "files": count, "bytes": path.stat().st_size,
            "sha256": sha256(path.read_bytes()).hexdigest(),
            "frozen_inputs": paired_files + sum(r["files"] for r in identity.values())}


def build(destination):
    if destination.suffix != ".zip" or destination.is_relative_to(ROOT / "results"):
        raise ValueError("Choose a ZIP destination outside the evidence tree")
    if destination.exists():
        raise FileExistsError(destination)
    names = {name: ROOT / name for name in (*ROOT_FILES, "AGENTS.md")}
    names["START_HERE.md"] = ROOT / "docs/l10-reproduction.md"
    model = ROOT / "results/l8-qwen25-role-claims-20261213"
    for name in ("manifest.json", *json.loads((model / "manifest.json").read_bytes())["sha256"]):
        item = model / name
        if not item.resolve().is_relative_to(model) or item.is_symlink():
            raise ValueError("Unexpected model artifact")
        names[item.relative_to(ROOT).as_posix()] = item
    for folder in (*PROJECT_DIRS, "docs", *("results/" + item for item in DATA)):
        for item in collect(ROOT / folder):
            if not item.resolve().is_relative_to(ROOT) or item.name.startswith(".env") and item.name != ".env.example":
                raise ValueError(f"Outside the selected inputs: {item}")
            names[item.relative_to(ROOT).as_posix()] = item
    temporary = destination.with_suffix(".zip.part")
    with ZipFile(temporary, "x", ZIP_DEFLATED, compresslevel=4) as archive:
        checksums = []
        for name, item in sorted(names.items()):
            body = item.read_bytes()
            if re.search(rb"(?m)^-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", body):
                raise ValueError(f"Unexpected private material: {name}")
            archive.writestr(name, body)
            checksums.append(f"{sha256(body).hexdigest()}  {name}\n")
        archive.writestr("SHA256SUMS", "".join(checksums))
    result = verify(temporary)
    destination.hardlink_to(temporary)
    temporary.unlink()
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("path", type=Path)
    cli.add_argument("--verify", action="store_true")
    args = cli.parse_args()
    print(json.dumps((verify if args.verify else build)(args.path.resolve())))
