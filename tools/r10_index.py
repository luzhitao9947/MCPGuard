"""Index Git, known delivery ZIPs and NEXT_TASK references without scanning live experiment bodies."""
import argparse
from collections import Counter
import csv
from hashlib import file_digest, sha1, sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
BASE = "ff6806e09f4baee13ba1fa3eda9d14f6c05f290f"
RELEASE = "MCPGuard-2.3-release.zip"
RESEARCH = "MCPGuard-Long-Horizon-research-results-20261213.zip"
COMBINED = "MCPGuard-Acceptance-and-Research-20261213.zip"
LEGACY = {
    "MCPGuard-2.1-research-hardening-20261204.zip": "5a5aace05a836c6b563ea9754756dd6756b0504360e020fc437808b39b5a2dbb",
    "MCPGuard-2.2-research-hardening-20261204.zip": "069472a37f462203d9f7b4176745d90ff0556fc3dacfac1175236bba37c91a0b",
    "MCPGuard-2.3-acceptance-snapshot-20261212.zip": "ae4a44739c4dcd2b0c2d0df7064d6db28cd920c5b749d6f6ed1e6ded53b68bfd",
}


def git(*args):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT)


def tree(revision):
    entries = {}
    for record in git("ls-tree", "-rz", revision).decode().split("\0"):
        if record:
            attrs, path = record.split("\t", 1)
            entries[path] = attrs.split()[2]
    return entries


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def check(ok, location):
    if not ok:
        raise ValueError(f"Identity mismatch: {location}")


def write_json(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def write_csv(path, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def references(value, key=""):
    if isinstance(value, dict):
        for name, entry in value.items():
            yield from references(entry, f"{key}.{name}" if key else name)
    elif isinstance(value, list):
        for i, entry in enumerate(value):
            yield from references(entry, f"{key}[{i}]")
    elif isinstance(value, str):
        if value.startswith(("/", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", value):
            yield key, "<host-only>"
        elif re.fullmatch(r"MCPGuard-[\w.-]+\.zip", value):
            yield key, "deliverables/" + value
        else:
            for name in re.findall(r"(?:^|\s)((?:results|deliverables|build|docs|tools|tests)/[\w./-]+)", value):
                if ".." not in PurePosixPath(name).parts:
                    yield key, name.rstrip("/")


def member_hash(archive, name):
    with archive.open(name) as stream:
        return file_digest(stream, "sha256").hexdigest()


def candidate():
    prefix = BASE + ":results/l10-qualified-20261213/"
    checks = json.loads(git("show", prefix + "checks.json"))
    payload = git("show", prefix + "research-build.zip")
    check(sha256(payload).hexdigest() == checks["zip_sha256"], "2.4 research build")
    with ZipFile(BytesIO(payload)) as z:
        for name, key in (("Release/mcpguard", "release_sha256"), ("installed/bin/mcpguard", "installed_sha256")):
            check(member_hash(z, name) == checks[key], name)
    return checks


def verify_release(archive, baseline):
    metadata = json.loads(archive.read("RELEASE.json"))
    for name, key in (("bin/mcpguard", "release_sha256"), ("installed/bin/mcpguard", "installed_sha256")):
        expected = baseline["inherited_release"]["gateway_sha256" if key == "release_sha256" else key]
        check(member_hash(archive, name) == metadata[key] == expected, name)
    frozen = member_hash(archive, "frozen-window/build/mcpguard")
    for item in baseline["verified_experiments"]:
        name = item["experiment_id"]
        row = metadata["long_windows"][name]
        checkpoint = json.loads(archive.read(f"windows/{name}/checkpoint.json"))
        check(row["gateway_sha256"] == frozen == item["binary_sha256"] and
              checkpoint["terminal"] == "completed" and checkpoint["counts"] == row["counts"] and
              sum(row["counts"].values()) == item["planned_offers"] == item["recorded"] ==
              checkpoint["offered"] == checkpoint["recorded"], name)


def archives(external, baseline, original, external_hashes):
    known = {RELEASE: baseline["release_packaging"]["sha256"],
             RESEARCH: "f7aea811297e96c86918cdf852f4bd2ac24489b4edd1fc3ebfa36197a08a327e",
             COMBINED: "3f3ede37bda84a84b00e3dea95cdd5b621ac854d334854947a4c7dd8baba8b17",
             Path(baseline["research_snapshot"]["path"]).name: baseline["research_snapshot"]["sha256"], **LEGACY}
    info, members = {}, {}
    for name, expected in known.items():
        row = info[name] = {"sha256": expected, "status": "NOT_SUPPLIED" if not external else "MISSING"}
        path = external / "deliverables" / name if external else None
        if not path or not path.is_file():
            continue
        check(digest(path) == expected, name)
        sidecar = path.with_suffix(".zip.sha256")
        if sidecar.exists():
            check(sidecar.read_text(encoding="utf-8-sig").split() == [expected, name], sidecar.name)
        with ZipFile(path) as z:
            row.update(status="LOCAL_PIN_MATCH" if name in LEGACY else "VERIFIED",
                       bytes=path.stat().st_size, entries=len(z.infolist()), sidecar=sidecar.exists())
            members["deliverables/" + name] = name
            if sidecar.exists():
                members["deliverables/" + name + ".sha256"] = sidecar.name
            check(len(z.namelist()) == len(set(z.namelist())), name)
            if name == RESEARCH:
                check(set(z.namelist()) == original.keys(), "historical Git paths")
                for entry, oid in original.items():
                    body = z.read(entry)
                    check(sha1(f"blob {len(body)}\0".encode() + body).hexdigest() == oid, entry)
                row["matched_git_blobs"] = len(original)
            elif name == RELEASE:
                verify_release(z, baseline)
                row["matched_long_windows"] = len(baseline["verified_experiments"])
            elif name == COMBINED:
                for nested in (RELEASE, RESEARCH):
                    check(member_hash(z, nested) == known[nested], nested)
                row["matched_nested_zips"] = [RELEASE, RESEARCH]
            for member in z.namelist():
                alias = member.replace("windows/", "results/", 1) if member.startswith("windows/") else member
                if alias in external_hashes:
                    check(member_hash(z, member) == external_hashes[alias], alias)
                if name == RESEARCH or alias not in members:
                    members[alias] = f"{name}!{member}"
    return info, members


def contains(paths, name):
    return name in paths or any(k.startswith(name + "/") for k in paths)


def classify(name, external, members, original, head, index):
    if name == "<host-only>":
        return {"location": "HOST_ONLY", "base": "", "head": "", "git_index": "", "workspace": "",
                "external_tree": "", "archive_member": ""}
    committed, staged, local = contains(head, name), contains(index, name), (ROOT / name).exists()
    old = (external / name).exists() if external else None
    member = members.get(name, "")
    if not member and not committed:
        folder = next((k for k in members if k.startswith(name + "/")), None)
        if folder:
            member = members[folder].rsplit("/", 1)[0] + "/*"
    location = ("HEAD" if committed else "INDEX_ONLY" if staged else "WORKSPACE_ONLY" if local else
                "EXTERNAL_ZIP" if member else "EXTERNAL_TREE" if old else "MISSING" if external else "NOT_SUPPLIED")
    return dict(location=location, base=contains(original, name), head=committed, git_index=staged, workspace=local,
                external_tree=old, archive_member=member)


def groups(paths):
    return Counter(p.split("/")[1] for p in paths if p.startswith("results/"))


def run(external, output):
    revision = git("rev-parse", "HEAD").decode().strip()
    original = tree(BASE)
    head = tree(revision) if revision != BASE else original
    index = set(git("ls-files", "-z").decode().split("\0")) - {""}
    baseline = json.loads(git("show", BASE + ":NEXT_TASK.json"))
    current = (ROOT / "NEXT_TASK.json").read_bytes()
    # Only small pre-existing handoff evidence files are hashed in the old tree.
    # Never walk through live experiments or follow recorded absolute paths.
    external_hashes = {}
    if external:
        external = external.resolve(strict=True)
        check(external != ROOT, "external tree must differ from this checkout")
        for name in baseline["evidence_paths"]:
            path = external / name
            if name not in original and path.is_file() and path.stat().st_size <= 1024 * 1024:
                check(path.resolve().is_relative_to(external), name)
                external_hashes[name] = digest(path)
    archives_found, members = archives(external, baseline, original, external_hashes)
    rows, totals = [], {}
    for label, data in (("handoff", baseline), ("current", json.loads(current))):
        evidence = Counter()
        for field, name in references(data):
            record = classify(name, external, members, original, head, index)
            if field.startswith("evidence_paths["):
                evidence[record["location"]] += 1
            rows.append(dict(snapshot=label, field=field, path=name, **record,
                             old_evidence_sha256=external_hashes.get(name, "")))
        check(sum(evidence.values()) == len(data.get("evidence_paths", [])), label + " evidence coverage")
        totals[label] = dict(evidence)
    old, committed, staged = groups(original), groups(head), groups(index)
    folders = {p.name for p in (ROOT / "results").iterdir() if p.is_dir() and
               (p.name in committed or not p.name.startswith("r10-index-"))}
    inventory = [dict(group=k, base_files=old[k], head_files=committed[k], index_files=staged[k], workspace=k in folders)
                 for k in sorted(set(old) | set(committed) | set(staged) | folders)]
    details = dict(base=BASE, head=revision, head_files=len(head), index_files=len(index),
                   local_handoff_refs=git("for-each-ref", "--format=%(refname) %(objectname)",
                       "refs/tags/archive-20261213", "refs/heads/archive-20261213", "refs/remotes/origin/archive-20261213"
                       ).decode().splitlines(),
                   next_task_sha256=sha256(current).hexdigest(), evidence_paths=totals,
                   base_files=len(original), base_results=sum(old.values()), head_results=sum(committed.values()),
                   index_results=sum(staged.values()), archives=archives_found, research_build=candidate(),
                   long_windows=[{k: row[k] for k in ("experiment_id", "binary_sha256", "planned_offers", "recorded", "scope")}
                                 for row in baseline["verified_experiments"]])
    output.mkdir()
    write_csv(output / "references.csv", rows)
    write_csv(output / "result-groups.csv", inventory)
    write_json(output / "index.json", details)
    write_json(output / "manifest.json", {"indexer_sha256": digest(Path(__file__)),
               "sha256": {p.name: digest(p) for p in sorted(output.iterdir()) if p.is_file()}})
    print(json.dumps({"head": revision, "evidence_paths": totals, "archives": {n: r["status"] for n, r in archives_found.items()}}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="fresh directory under results")
    parser.add_argument("--external-root", type=Path, help="optional old MCPGuard tree with deliverables/")
    args = parser.parse_args()
    run(args.external_root, args.output)
