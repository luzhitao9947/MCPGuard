"""Rebuild paired L3 and L4 figures from the archived experiment manifests."""
import argparse
import csv
import json
from pathlib import Path
from xml.etree import ElementTree as ET

if __package__:
    from .l4_pareto import analyze, digest, read, verify_inputs
else:
    from l4_pareto import analyze, digest, read, verify_inputs


L3 = "l3-row-pairs-20261213"
L4 = "l4-metered-holdout-20261213-r2"
WIDTH = 1120
INK, MUTED, RULE = "#172e43", "#40566c", "#b9c6ce"
BLUE, TEAL, AMBER = "#30659d", "#08796d", "#925625"


def paired_rows(directory):
    verify_inputs(directory)
    plans = read(directory / "plan.json")
    report = read(directory / "report.json")
    if len(plans) != 4 or len(report["pairs"]) != 4:
        raise ValueError("Expected four paired runs")
    rows = []
    for index, (plan, pair) in enumerate(zip(plans, report["pairs"], strict=True)):
        if pair["pair"] != index or pair["limit"] != plan["rows"] or list(pair["arms"]) != plan["order"]:
            raise ValueError(f"Unpaired run {index}")
        row = {"pair": index, "row_limit": plan["rows"], "first_mode": plan["order"][0], "critical_offered": 3}
        for mode in ("sync", "async"):
            raw = read(directory / f"{index}-{mode}.json")
            summary = pair["arms"][mode]
            if ([call["trace"] for call in raw["requests"]] != plan["ids"] or
                    [call["status"] for call in raw["requests"]] != [200, 503, 503, 503]):
                raise ValueError(f"Unexpected offer plan in pair {index}")
            groups = set()
            for batch in raw["collector"]:
                identities = {span["traceId"] for span in batch["spans"]}
                if len(batch["spans"]) != 4 or len(identities) != 1 or len({span["spanId"] for span in batch["spans"]}) != 4:
                    raise ValueError("Incomplete or mixed collector group")
                groups.update(identities)
            critical = len(groups.intersection(plan["ids"][1:]))
            losses = raw["accounting"]["loss_spans_by_reason"]["spool_row_limit"]
            if (len(groups) != len(raw["collector"]) or not groups.issubset(plan["ids"]) or
                    critical != summary["confirmed_critical"] or losses != summary["row_limit_spans"] or
                    raw["final_metrics"]["mcpguard_telemetry_export_spans_delivered_total"] != 4 * len(groups)):
                raise ValueError(f"Unreconciled collector evidence in pair {index}, {mode}")
            row[mode + "_confirmed"] = critical
            row[mode + "_row_limit_span_losses"] = losses
        row["async_minus_sync"] = row["async_confirmed"] - row["sync_confirmed"]
        if row["async_minus_sync"] != pair["delta"]:
            raise ValueError("Pair difference disagrees with the report")
        rows.append(row)
    return rows


def holdout_rows(directory):
    checked = analyze(directory)
    if len(checked["windows"]) != 3:
        raise ValueError("Expected three paired holdout windows")
    rows = []
    for seed, window in checked["windows"].items():
        if window["requests_per_arm"] != 20:
            raise ValueError("Unexpected holdout denominator")
        for arm in ("E+", "G", "F"):
            point = window["points"][arm]
            rows.append({"seed": seed, "arm": arm, "requests": window["requests_per_arm"],
                         "exact": point["network"], "first_hop_body_bytes": point["first_hop_bytes"],
                         "second_hop_body_bytes": point["second_hop_bytes"], "local_audit_bytes": point["audit_bytes"]})
    return rows


def label(svg, x, y, text, size=16, color=INK, anchor="start", weight=400):
    node = ET.SubElement(svg, "text", x=str(x), y=str(y), fill=color,
                         **{"text-anchor": anchor, "font-size": str(size), "font-weight": str(weight)})
    node.text = str(text)


def rule(svg, y):
    ET.SubElement(svg, "line", x1="32", x2=str(WIDTH - 32), y1=str(y), y2=str(y), stroke=RULE)


def figure(height, title, caption):
    svg = ET.Element("svg", xmlns="http://www.w3.org/2000/svg", width=str(WIDTH), height=str(height),
                     viewBox=f"0 0 {WIDTH} {height}", role="img", **{"font-family": "Arial, Helvetica, sans-serif"})
    ET.SubElement(svg, "title").text = title
    ET.SubElement(svg, "desc").text = caption
    label(svg, 32, 38, title, 25, weight=700)
    label(svg, 32, 66, caption, 16, MUTED)
    return svg


def bar(svg, x, y, width, value, maximum, color):
    length = width * value / maximum
    ET.SubElement(svg, "rect", x=str(x), y=str(y - 12), width=f"{length:g}", height="14", fill=color)
    label(svg, x + width + 72, y, f"{value} / {maximum}", 16, color, "end", 700)


def retention_plot(rows):
    svg = figure(360, "Critical groups delivered under a fixed SQLite row limit",
                 "Each paired run included three critical requests while the collector held its first reply for 300 ms.")
    for x, title, anchor in ((32, "Pair", "start"), (103, "Rows", "start"), (185, "Run order", "start"),
                             (370, "Synchronous", "start"), (631, "Asynchronous", "start"), (1088, "Async minus sync", "end")):
        label(svg, x, 104, title, 15, MUTED, anchor, 700)
    rule(svg, 117)
    for i, row in enumerate(rows):
        y = 151 + 46 * i
        if i == 2:
            rule(svg, y - 27)
        label(svg, 32, y, row["pair"])
        label(svg, 117, y, row["row_limit"], weight=700)
        label(svg, 185, y, "Sync first" if row["first_mode"] == "sync" else "Async first")
        bar(svg, 370, y, 154, row["sync_confirmed"], row["critical_offered"], BLUE)
        bar(svg, 631, y, 154, row["async_confirmed"], row["critical_offered"], TEAL)
        label(svg, 1088, y, row["async_minus_sync"], 17, AMBER if row["async_minus_sync"] < 0 else INK, "end", 700)
    rule(svg, 310)
    label(svg, 32, 339, "One confirmed group requires all four spans. The four-row control changes capacity for both modes.", 15, MUTED)
    return svg


def diagnosis_plot(rows):
    svg = figure(560, "O7 exact diagnoses with a 24,576-byte second-hop limit",
                 "E+ retains upload evidence. G selects boundary fields. F also uses the local audit log.")
    for x, title, anchor in ((32, "Seed", "start"), (155, "Arm", "start"), (228, "Exact matches", "start"),
                             (708, "First hop (B)", "end"), (897, "Second hop (B)", "end"), (1088, "Local audit (B)", "end")):
        label(svg, x, 104, title, 15, MUTED, anchor, 700)
    rule(svg, 117)
    for i, row in enumerate(rows):
        y = 147 + 40 * i + 12 * (i // 3)
        if i and i % 3 == 0:
            rule(svg, y - 31)
        if i % 3 == 1:
            label(svg, 32, y, row["seed"], weight=700)
        color = {"E+": BLUE, "G": TEAL, "F": AMBER}[row["arm"]]
        label(svg, 155, y, row["arm"], 16, color, weight=700)
        bar(svg, 228, y, 234, row["exact"], row["requests"], color)
        for x, key in ((708, "first_hop_body_bytes"), (897, "second_hop_body_bytes"), (1088, "local_audit_bytes")):
            label(svg, x, y, f"{row[key]:,}", 16, INK, "end")
    rule(svg, 512)
    label(svg, 32, 541, "The relay receives the first hop and forwards the second. Each hop counts OTLP body bytes only.", 15, MUTED)
    return svg


def render(directory, stem, rows, svg):
    with (directory / f"{stem}.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    ET.indent(svg)
    with (directory / f"{stem}.svg").open("xb") as stream:
        ET.ElementTree(svg).write(stream, encoding="utf-8", xml_declaration=True)


def build(root, output):
    sources = [root / "results" / name for name in (L3, L4)]
    pairs, holdout = paired_rows(sources[0]), holdout_rows(sources[1])
    output.mkdir()
    render(output, "critical-groups", pairs, retention_plot(pairs))
    render(output, "diagnosis-costs", holdout, diagnosis_plot(holdout))
    manifest = {"input_manifests": {path.name: digest(path / "manifest.json") for path in sources},
                "generator_sha256": digest(Path(__file__)),
                "analysis_sha256": digest(Path(__file__).with_name("l4_pareto.py")),
                "sha256": {path.name: digest(path) for path in sorted(output.iterdir())}}
    with (output / "manifest.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(manifest, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("project_root", type=Path)
    cli.add_argument("new_output", type=Path)
    args = cli.parse_args()
    build(args.project_root, args.new_output)
