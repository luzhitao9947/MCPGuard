"""Offline correlation of the four actual ZCode turns. Does not send model or MCP requests."""
from datetime import datetime
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LABEL = {"metrics__sample":"mcp__mcpguard__metrics_sample", "diagnostics__probe":"mcp__mcpguard__diagnostics_probe"}


def read(path):
    return json.loads((ROOT / path).read_bytes())


def ms(timestamp):
    return round(datetime.fromisoformat(timestamp).timestamp() * 1000)


def one(items):
    value, = items
    return value


def main():
    events = read("client-events.json")
    watched = read("monitor-a/result.json")
    reopened = read("reopen-b/result.json")
    assert watched["verified"] and not watched["writes"] and not watched["before"]["calls"]
    assert reopened["verified"] and reopened["reconnected"] and not reopened["writes"]
    assert reopened["epoch"] == watched["epoch"] and not watched["errors"] and not reopened["errors"]
    results, traces, sessions = [], set(), set()
    cases = [("task-a", "round-ab", 4, ["metrics__sample","diagnostics__probe"]),
             ("task-b", "round-ab", 8, ["diagnostics__probe"]),
             ("hidden", "round-hidden", 4, []), ("retry", "round-retry", 6, ["diagnostics__probe"])]
    for name, folder, list_seq, expected in cases:
        cli = read(name + "-individual/cli.json")
        assert cli["code"] == 0 and cli["mode"] == "guarded"
        row = one(cli["rows"])
        sessions.add(row["sessionId"])
        turn = [e for e in events if e["traceId"] == row["traceId"] and e["sessionId"] == row["sessionId"]]
        connection = one(e for e in turn if e["event"] == "mcp.server.connected")
        assert connection["mcpClientName"] == "zcode" and connection["mcpClientVersion"] == "0.18.4"
        assert connection["transport"] == "http" and connection["mcpProtocolVersion"] == "2026-07-28"
        assert connection["mcpServerName"] == "mcpguard" and connection["mcpProtocolEra"] == "modern"
        assert one(e for e in turn if e["event"] == "turn.completed")["turnId"] == row["turnId"]
        models = [e for e in turn if e["event"] == "model.request.completed"]
        assert models and all(e["modelId"] == "GLM-5.4" and
                              e["providerId"] == "account:bigmodel-individual-coding-plan" for e in models)
        started = [e for e in turn if e["event"] == "tool.call.started"]
        done = [e for e in turn if e["event"] == "tool.call.completed"]
        assert [t["toolName"] for t in started] == [t["toolName"] for t in done] == [LABEL[t] for t in expected]
        assert not any(t["event"] == "tool.call.failed" for t in turn)
        page = read(folder + "/calls.json")
        assert not page["lost"] and not page["dropped"] and not page["more"]
        assert read(folder + "/run.json")["epoch"] == page["epoch"]
        calls = page["calls"]
        discover, listing = calls[list_seq-2:list_seq]
        assert discover["method"] == "server/discover" and listing["method"] == "tools/list"
        assert discover["http_status"] == listing["http_status"] == 200
        assert listing["seq"] == list_seq and connection["toolCount"] == listing["summary"]["tool_count"]
        if not expected:
            assert listing["summary"]["names"] == ["metrics__sample"] and listing["decision"] == "DENY"
            assert listing["reason"] == "definition_quarantined" and "没有" in row["response"]
            assert not any(c["method"] == "tools/call" for c in calls)
        else:
            assert set(listing["summary"]["names"]) == set(LABEL)
        upstream, gateway = read(folder+"/upstream.json"), read(folder+"/gateway.json")
        sample = {"turn":name, "catalog":listing["summary"], "calls":[]}
        for i, tool in enumerate(expected):
            call = calls[list_seq+i]
            tid = call["trace_id"]
            assert tid not in traces
            traces.add(tid)
            assert call["tool"] == tool and call["http_status"] == 200 and call["outcome"] == "success"
            assert call["decision"] == "ALLOW" and call["method"] == "tools/call"
            pair = one(s for s in call["upstreams"] if s["method"] == "tools/call")
            assert pair["submitted"] and pair["http_status"] == 200
            branch = one(g for g in gateway if g["trace_id"] == tid and g["span_id"] == pair["span_id"])
            assert branch["parent_span_id"] == call["span_id"] and branch["event"] == "mcp.upstream.request"
            peer = one(s for s in upstream if s["trace_id"] == tid and s.get("parent_span_id") == pair["span_id"])
            assert peer["event"] == "mcp.server.receive" and peer["attributes"]["mcp.method"] == "tools/call"
            execute = one(s for s in upstream if s["trace_id"] == tid and s["event"] == "mcp.tool.execute")
            assert execute["parent_span_id"] == peer["span_id"] and execute["attributes"]["mcp.tool.name"] == tool.split("__")[1]
            observation = peer["attributes"]["observation"]
            assert observation["node"] == "gateway" and observation["provenance"] == "observed"
            assert all(observation[k] == v for k,v in call["summary"].items())
            assert str(observation["observed_at_ms"]) in row["response"]
            if tool == "diagnostics__probe":
                assert observation["tcp_status"] == "connected" and str(observation["elapsed_us"]) in row["response"]
            else:
                assert all(k in row["response"] and str(v) in row["response"] for k,v in observation["metrics"].items())
            measurement = {"tool":tool, "gateway_trace":tid, "actual":observation}
            if name=="task-a":
                assert watched["after"]["calls"][list_seq+i] == call
                dom = watched["visible"][tid]
                assert dom["ended"] == call["at_ms"] and dom["received"] >= ms(done[i]["timestamp"])
                measurement["cross_clock_delta_ms"] = dom["deltaMs"]
                measurement["windows_cli_complete_to_dom_ms"] = dom["received"]-ms(done[i]["timestamp"])
                measurement["windows_cli_start_to_dom_ms"] = dom["received"]-ms(started[i]["timestamp"])
            if name == "task-b":
                assert tid not in watched["visible"] and tid in reopened["visible"]
            sample["calls"].append(measurement)
        results.append(sample)
    assert len(sessions)==1 and len(traces)==4
    assert read("round-approved/calls.json") == read("round-hidden/calls.json")
    changed = one(p for p in read("round-hidden/pins.json") if p["tool"] == "diagnostics__probe")
    revision = read("round-hidden/definitions.json")["diagnostics__probe"]
    assert changed["approved"] == revision["baseline"]["digest"] and changed["pending"] == revision["current_digest"]
    assert set(changed["changed_sections"]) == {"description","inputSchema"}
    assert read("round-hidden/reader-post.json")["status"] == 403
    after = one(p for p in read("round-retry/pins.json") if p["tool"] == changed["tool"])
    assert not after["pending"] and after["approved"] == changed["pending"]
    receipt = read("admin/result.json")
    assert receipt["verified"] and receipt["writes"] == ["/approve"] and "网关已应用操作" in receipt["approval"]
    assert read("restart-2/result.json")["relogin"] and read("restart-2/result.json")["verified"]
    assert read("stopped.json")["status"] == "failed" and read("restored.json")["toolCount"] == 2
    assert one(p for p in read("restored-run/pins.json") if p["tool"] == changed["tool"])["approved"] == changed["approved"]
    return {"verified":True, "turns":results, "unique_tool_traces":len(traces),
            "scope":"One local ZCode CLI session. Different client and gateway trace namespaces. Windows and WSL clocks can differ."}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    print(json.dumps(main(),indent=2))
