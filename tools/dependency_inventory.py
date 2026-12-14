"""Inventory a local Ubuntu release build and its actual linked dependencies."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess


BUILD_MODULES = ("libevent", "libcurl", "json-c", "libpcre2-8", "icu-uc", "sqlite3", "libcrypto")


def run(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=15).stdout.strip()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def resolve_package(path):
    resolved = str(Path(path).resolve(strict=True))
    alternatives = (path, resolved, resolved.removeprefix("/usr"))
    for candidate in dict.fromkeys(alternatives):
        found = run("dpkg-query", "-S", candidate, check=False)
        owners = {package for line in found.splitlines() for package, separator, filename in [line.partition(": ")]
                  if separator and filename == candidate and re.fullmatch(r"[a-z0-9.+-]+(?::[a-z0-9-]+)?", package)}
        if len(owners) == 1:
            return owners.pop(), resolved
    raise RuntimeError(f"No unambiguous installed package owns {path}")


def inventory(binary, output, research=False, release_24=False):
    if research and release_24:
        raise ValueError("Conflicting build identities")
    associations = defaultdict(dict)
    linked = run("ldd", str(binary))
    for line in linked.splitlines():
        if "not found" in line:
            raise RuntimeError(line.strip())
        items = line.split()
        path = items[2] if len(items) >= 3 and items[1] == "=>" else items[0]
        if path.startswith("/"):
            package, path = resolve_package(path)
            associations[package][path] = "runtime"
    if not associations:
        raise RuntimeError("No linked dependencies found")
    for module in BUILD_MODULES:
        location = run("pkg-config", "--variable=pcfiledir", module)
        package, path = resolve_package(str(Path(location) / (module + ".pc")))
        associations[package][path] = "build"

    name = "MCPGuard-long-horizon-WSL-research" if research else "MCPGuard-2.3-WSL-candidate"
    binary_sha = digest(binary)
    version = "research-" + binary_sha[:12] if research else "2.3-candidate"
    if release_24:
        name, version = "MCPGuard-2.4-WSL", "2.4"
    binary_id = "SPDXRef-MCPGuard"
    packages = [{"name": name, "SPDXID": binary_id, "versionInfo": version,
                 "downloadLocation": "NOASSERTION", "filesAnalyzed": False, "licenseConcluded": "NOASSERTION",
                 "licenseDeclared": "NOASSERTION", "copyrightText": "NOASSERTION",
                 "checksums": [{"algorithm": "SHA256", "checksumValue": binary_sha}]}]
    relations = [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES", "relatedSpdxElement": binary_id}]
    catalog = {}
    for index, (owner, paths) in enumerate(sorted(associations.items()), 1):
        package, version, architecture = run("dpkg-query", "-W", "-f=${Package}\t${Version}\t${Architecture}", owner).split("\t")
        identity = f"SPDXRef-Ubuntu-{index}"
        license_file = Path("/usr/share/doc") / package / "copyright"
        if not license_file.is_file():
            raise RuntimeError(f"Missing installed copyright notice for {owner}")
        notice = output / "copyright" / (owner.replace(":", "_") + ".txt")
        shutil.copyfile(license_file, notice)
        catalog[owner] = {"version": version, "architecture": architecture,
            "installed_files": {path: {"role": role, "sha256": digest(Path(path))} for path, role in sorted(paths.items())},
            "copyright": str(notice.relative_to(output)), "copyright_sha256": digest(notice)}
        packages.append({"name": package, "SPDXID": identity, "versionInfo": version, "downloadLocation": "NOASSERTION",
            "filesAnalyzed": False, "licenseConcluded": "NOASSERTION", "licenseDeclared": "NOASSERTION",
            "copyrightText": "NOASSERTION", "comment": f"Ubuntu {architecture} package. Installed notice: {notice.relative_to(output)}"})
        relations.append({"spdxElementId": binary_id, "relationshipType": "DEPENDS_ON", "relatedSpdxElement": identity})

    created = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    document = {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT", "name": name,
                "documentNamespace": f"https://mcpguard.invalid/spdx/{binary_sha}/{created}",
                "creationInfo": {"created": created, "creators": ["Tool: MCPGuard-dependency-inventory"]},
                "packages": packages, "relationships": relations}
    return document, catalog


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("output", type=Path)
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument("--research", action="store_true", help="identify a non-release research executable by digest")
    identity.add_argument("--release-24", action="store_true", help="inventory the MCPGuard 2.4 WSL release")
    args = parser.parse_args()
    (args.output / "copyright").mkdir()
    sbom, dependencies = inventory(args.binary.resolve(strict=True), args.output, args.research, args.release_24)
    for name, value in (("mcpguard.spdx.json", sbom), ("installed-packages.json", dependencies)):
        (args.output / name).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    print(f"Recorded {len(dependencies)} installed Ubuntu packages")
