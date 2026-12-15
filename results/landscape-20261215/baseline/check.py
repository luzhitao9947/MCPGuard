"""Offline audit. Never start a model, server, login, or network request."""
import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[3]
COMMIT = "23e4d32b9d5e08747b4f2bc4afe905cfd0798805"
PREFIX = "results/zcode-20261214/"
PROBE = "diagnostics__probe"
SAMPLE = "metrics__sample"


def one(rows):
    value, = rows
    return value


def millis(text):
    return round(datetime.fromisoformat(text).timestamp() * 1000)


def audit(source):
    # Use the original tree for source verification. A current export can still audit
    # the preserved data without pretending its newer TypeScript is the old release.
    def file(name):
        if source == "commit":
            return subprocess.check_output(["git", "--no-optional-locks", "cat-file", "blob",
                                            COMMIT + ":" + name], cwd=ROOT)
        return (ROOT / name).read_bytes()

    sums = {}
    for line in file("SHA256SUMS").decode().splitlines():
        h, name = line.split("  ", 1)
        sums[name] = h

    def original(name):
        data = file(PREFIX + name)
        assert sha256(data).hexdigest() == sums[PREFIX + name], name
        return data

    def read(name):
        return json.loads(original(name + ".json"))

    counts = {}
    if source == "commit":
        for kind, name in (("C_and_fixture", "core/final-sources.sha256"),
                           ("web_and_lock", "web/final/inputs.sha256")):
            checked = []
            for row in original(name).decode().splitlines():
                h, path = row.split("  ", 1)
                if not path.startswith("web-admin/dist/"):
                    assert sums[path] == h == sha256(file(path)).hexdigest(), path
                    checked.append(path)
            counts[kind] = len(checked)
        assert counts == {"C_and_fixture": 66, "web_and_lock": 7}

    # Derive business calls from all upstream execution events, including a check
    # for unexpected executions. The two retry snapshots are cumulative.
    by_name = {}
    checks = {}
    traces = set()
    for group in ("round-ab", "round-hidden", "round-approved", "round-retry"):
        gateway = read(group + "/gateway")
        peers = read(group + "/upstream")
        page = read(group + "/calls")
        assert page["epoch"] == read(group + "/run")["epoch"]
        calls = page["calls"]
        assert list(range(1, page["latest"] + 1)) == [v["seq"] for v in calls]
        assert page["capacity"] == 128 and not any(page[k] for k in ("lost", "dropped", "more"))
        business = [v for v in calls if v["method"] == "tools/call"]
        executions = [s for s in peers if s["event"] == "mcp.tool.execute"]
        assert Counter(s["trace_id"] for s in executions) == Counter(v["trace_id"] for v in business)
        assert len(business) == {"round-ab":3, "round-hidden":0, "round-approved":0, "round-retry":1}[group]
        for call in business:
            tid = call["trace_id"]
            assert tid not in traces and call["decision"] == "ALLOW" and call["outcome"] == "success"
            traces.add(tid)
            root = one(s for s in gateway if s["trace_id"] == tid and s["event"] == "mcp.gateway.receive")
            assert root["span_id"] == call["span_id"] and root["attributes"]["mcp.tool.name"] == call["tool"]
            branches = [s for s in gateway if s["trace_id"] == tid and s["event"] == "mcp.upstream.request"]
            assert [s["attributes"]["mcp.method"] for s in branches] == ["tools/list", "tools/call"]
            assert [s["span_id"] for s in branches] == [u["span_id"] for u in call["upstreams"]]
            assert all(s["parent_span_id"] == root["span_id"] for s in branches)
            peer = one(s for s in peers if s["trace_id"] == tid and s["event"] == "mcp.server.receive"
                       and s["attributes"]["mcp.method"] == "tools/call")
            executed = one(s for s in executions if s["trace_id"] == tid)
            assert peer["parent_span_id"] == branches[1]["span_id"] and executed["parent_span_id"] == peer["span_id"]
            assert call["tool"] == peer["attributes"]["mcp.server.name"] + "__" + executed["attributes"]["mcp.tool.name"]
            assert call["http_status"] == root["attributes"]["http.response.status_code"] == peer["attributes"]["http.response.status_code"] == 200
            data = peer["attributes"]["observation"]
            assert data["node"] == "gateway" and data["provenance"] == "observed"
            assert all(data[k] == v for k, v in call["summary"].items())
            label = {"round-ab":{5:"A1",6:"A2",9:"B"}, "round-retry":{7:"D"}}[group][call["seq"]]
            by_name[label] = dict(trace=tid, tool=call["tool"], observation=data,
                live_us=call["duration_us"], root_us=root["duration_us"],
                live_branches_us=[a["duration_us"] for a in call["upstreams"]],
                trace_branches_us=[a["duration_us"] for a in branches],
                receive_us=peer["duration_us"], execution_us=executed["duration_us"],
                span_ids=[s["span_id"] for s in (root, branches[1], peer, executed)])
    assert len(traces) == 4 and {k:v["tool"] for k,v in by_name.items()} == {"A1":SAMPLE,"A2":PROBE,"B":PROBE,"D":PROBE}

    # Independent attribution across namespaces uses client turns, observed values
    # and tool order. There is no common client/gateway trace identifier.
    events = read("client-events")
    assert len({e["sessionId"] for e in events}) == 1
    monitor = read("monitor-a/result")["visible"]
    checks["turns"] = []
    for label, folder, members in (("A","task-a",["A1","A2"]),("B","task-b",["B"]),
                                    ("C","hidden",[]),("D","retry",["D"])):
        result = read(folder+"-individual/cli")
        row = one(result["rows"])
        subset = [e for e in events if e["traceId"] == row["traceId"] and e["sessionId"] == row["sessionId"]]
        assert result["code"] == 0 and one(e for e in subset if e["event"] == "turn.completed")["turnId"] == row["turnId"]
        connection = one(e for e in subset if e["event"] == "mcp.server.connected")
        assert connection["mcpClientName"] == "zcode" and connection["mcpClientVersion"] == "0.18.4"
        assert connection["mcpProtocolVersion"] == "2026-07-28" and connection["transport"] == "http"
        assert connection["toolCount"] == (1 if label == "C" else 2)
        assert {(e["providerId"],e["modelId"]) for e in subset if e["event"] == "model.request.completed"} == {
            ("account:bigmodel-individual-coding-plan","GLM-5.4")}
        ends = [e for e in subset if e["event"] == "tool.call.completed"]
        assert len(ends) == len(members) and not any(e["event"] == "tool.call.failed" for e in subset)
        checks["turns"].append(dict(turn=label,visible_tools=connection["toolCount"],executions=len(ends)))
        for end, key in zip(ends,members):
            item = by_name[key]
            assert end["toolName"] == "mcp__mcpguard__"+item["tool"].replace("__","_")
            obs = item["observation"]
            assert str(obs["observed_at_ms"]) in row["response"]
            if "metrics" in obs:
                for k, v in obs["metrics"].items():
                    assert re.search(re.escape(k)+r"\x60\s*\|\s*"+str(v)+r"\b", row["response"]), k
            else:
                assert obs["tcp_status"] == "connected" and re.search(r"\b"+str(obs["elapsed_us"])+r"\b",row["response"])
            if label == "A":
                dom = monitor[item["trace"]]
                item["windows_complete_to_dom_ms"] = dom["received"]-millis(end["timestamp"])
                item["windows_minus_wsl_ms"] = dom["received"]-dom["ended"]
    assert by_name["B"]["trace"] not in monitor and by_name["B"]["trace"] in read("reopen-b/result")["visible"]
    changed = read("round-hidden/definitions")[PROBE]
    pending = one(p for p in read("round-hidden/pins") if p["tool"] == PROBE)
    assert changed["baseline"]["digest"] == pending["approved"]
    assert changed["current_digest"] == pending["pending"] != pending["approved"]
    assert set(pending["changed_sections"]) == {"description","inputSchema"}
    lengths = [d["inputSchema"]["properties"]["node"]["maxLength"]
               for d in (changed["baseline"]["definition"],changed["current"])]
    assert lengths == [48,16] and len("gateway") <= min(lengths)
    listings = [v for v in read("round-hidden/calls")["calls"] if v["method"] == "tools/list"]
    assert listings and all(v["decision"] == "DENY" and v["http_status"] == 200 and
        v["reason"] == "definition_quarantined" and v["summary"]["names"] == [SAMPLE] for v in listings)
    assert read("round-hidden/reader-post")["status"] == 403
    for src in ("calls","upstream","gateway"):
        assert read("round-hidden/"+src) == read("round-approved/"+src)
    approval = one(v for v in read("round-approved/audit") if v["operation"] == "approve")
    assert approval["outcome_scope"] == "sqlite_commit" and approval["outcome"] == "published"
    receipt = read("admin/result")
    assert receipt["writes"] == ["/approve"] and f"#{approval['ticket']}" in receipt["approval"]
    assert "网关已应用操作" in receipt["approval"]
    assert one(p for p in read("round-approved/pins") if p["tool"] == PROBE)["approved"] == pending["pending"]
    assert read("round-hidden/run") == read("round-retry/run") and read("round-hidden/run")["epoch"] != read("round-ab/run")["epoch"]
    for name in ("core/source-debug","core/source-asan"):
        cap = read(name)
        assert cap["retained"] == 128 and cap["missed"] == 12 and cap["next_instance"]["reset"] and not cap["next_instance"]["calls"]
    return dict(baseline=COMMIT, inputs=source, verified_sources=counts, calls=by_name,
                turns=checks["turns"], changed_max_length=lengths, executions_at_approval=0,
                archive_only=True, live_model_run=False)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions for the audit")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", action="store_true", help="read the frozen Git commit, including source identities")
    print(json.dumps(audit("commit" if parser.parse_args().commit else "export"),indent=2))
