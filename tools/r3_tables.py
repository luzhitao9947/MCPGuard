"""Build offline R3 tables from checked request and dispatch IDs, including non-improving pairs."""
import argparse
from collections import Counter
import csv
from pathlib import Path
from statistics import quantiles

from r3_paired import ARMS, digest, read, require, verify, write


def write_csv(path, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def tables(source, output):
    verify(source)
    spec = read(source / "design.json")
    require(not spec["smoke"], "formal triplets required")
    checked = read(source / "observed.json")
    classes, costs, paired = [], [], []
    for name, job in spec["jobs"].items():
        done = {}
        for arm in ARMS:
            base = source / name / arm
            rows = read(base / "requests.json")
            events = read(base / "dispatch.json")
            observed = checked[name][arm]
            key = dict(window=name, policy=arm, position=job["policies"].index(arm) + 1)
            done[arm] = {}
            for actor, fields in [("all", observed["observed"]), *observed["actors"].items()]:
                for kind, values in fields.items():
                    subset = [r for r in rows if (actor == "all" or str(r["actor"]) == actor)
                              and (kind == "all" or kind == r["kind"])]
                    ok = {r["id"] for r in subset if r.get("semantic_success")}
                    require(len(ok) == values["semantic_success"], base)
                    queue = [int(r["queue_us"]) for r in subset if r["id"] in ok and r.get("queue_us") is not None]
                    queued = quantiles(queue, n=100, method="inclusive")[94] if len(queue) > 1 else None
                    done[arm][actor, kind] = ok
                    rejects = values["rejections"]
                    classes.append(dict(**key, actor=actor, kind=kind, offered=len(subset), sent=values["sent"],
                                        completed=len(ok), deadline=values["deadline_success"], goodput=values["goodput_per_s"],
                                        p95_us=values["success_p95_us"], p99_us=values["success_p99_us"],
                                        queue_samples=len(queue), queue_p95_us=queued, rejected_503=sum(rejects.values()),
                                        full=rejects.get("gateway_queue_full", 0), timeout=rejects.get("gateway_queue_timeout", 0),
                                        quota=rejects.get("gateway_principal_limit", 0) + rejects.get("gateway_tenant_limit", 0),
                                        cancelled=values["client"].get("cancel_after_progress", 0)))
            ids = {r["id"] for r in rows if r["kind"] == "catalog"}
            failed = ids - done[arm]["all", "catalog"]
            charged = Counter(e["server"] for e in events if e["id"] in failed)
            require(sum(charged.values()) == observed["failed_catalog_dispatches"], base)
            costs.append(dict(**key, dispatches=len(events), preflights=observed["preflights"],
                              failed_catalog_reads=sum(charged.values()), failed_fast=charged["operations"],
                              failed_slow=charged["documents"], cpu_ticks=observed["cpu_ticks"],
                              rss_peak_kib=observed["rss_peak_kib"],
                              **{f"{server}_{metric}": value for server, slot in observed["slots"].items()
                                 for metric, value in slot.items()}))
        for reference in ARMS[:2]:
            for (actor, kind), candidate in done[ARMS[-1]].items():
                baseline = done[reference][actor, kind]
                paired.append(dict(window=name, reference=reference, actor=actor, kind=kind,
                                   both_ok=len(baseline & candidate), lost=len(baseline - candidate),
                                   gained=len(candidate - baseline), net=len(candidate) - len(baseline)))
    output.mkdir()
    for filename, rows in (("classes.csv", classes), ("costs.csv", costs), ("matched.csv", paired)):
        write_csv(output / filename, rows)
    write(output / "verification.json", dict(manifest_sha256=digest(source / "manifest.json"),
          tables_sha256=digest(Path(__file__)), sha256={p.name: digest(p) for p in sorted(output.glob("*.csv"))}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    tables(args.source, args.output)
