"""Verify the retained December 15 desktop session without contacting the client or gateway."""
from collections import Counter
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parent


def read(name):
    return json.loads((ROOT/name).read_bytes())


def one(seq):
    item, = seq
    return item


def verify():
    a, b = [read("desktop-"+t+"/browser.json") for t in ("A", "B")]
    for run in (a,b):
        assert run["verified"] and not run["errors"] and not run["writes"]
        assert all(view["width"] == view["scroll"] for view in run["views"])
        for path, record in run["assets"].items():
            assert record["status"] == 200 and record == a["assets"][path]
    assert a["before"]["latest"] == 0
    assert a["after"]["calls"] == b["before"]["calls"][:4] and b["after"]["calls"] == b["before"]["calls"]
    assert a["epoch"] == b["epoch"] and len(a["after"]["calls"]) == 4
    assert not b["after"]["lost"] and not b["after"]["dropped"]
    events = read("desktop-events.json")
    assert len({e["sessionId"] for e in events}) == 1
    connection = one(e for e in events if e["event"] == "mcp.server.connected")
    assert connection["toolCount"] == 2 and connection["mcpServerName"] == "mcpguard"
    assert connection["mcpProtocolVersion"] == "2026-07-28" and connection["transport"] == "http"
    turns = [e["turnId"] for e in events if e["event"] == "turn.completed"]
    assert len(turns) == 3
    clients = [e for e in events if e["event"] == "tool.call.completed"]
    assert not any(e["event"] == "tool.call.failed" for e in events)
    assert [e["toolName"] for e in clients if e["toolName"] != "ToolSearch"] == [
        "mcp__mcpguard__metrics_sample","mcp__mcpguard__diagnostics_probe","mcp__mcpguard__diagnostics_probe"]
    clients = [e for e in clients if e["toolName"] != "ToolSearch"]
    assert [e["turnId"] for e in clients] == [turns[1],turns[1],turns[2]]
    gateway, upstream = read("gateway.json"), read("upstream.json")
    rows = b["after"]["calls"]
    assert [r["method"] for r in rows] == ["server/discover","tools/list"] + ["tools/call"]*3
    assert rows[1]["summary"]["names"] == ["metrics__sample","diagnostics__probe"]
    assert len({r["trace_id"] for r in rows}) == len(rows)
    assert Counter(r["event"] for r in upstream)["mcp.tool.execute"] == 3
    results=[]
    for row,client in zip(rows[2:],clients,strict=True):
        assert client["modelId"] == "GLM-5.4" and client["providerId"] == "account:bigmodel-individual-coding-plan"
        assert client["toolName"] == "mcp__mcpguard__" + row["tool"].replace("__","_")
        tid = row["trace_id"]
        assert row["outcome"] == "success" and row["http_status"] == 200 and row["decision"] == "ALLOW"
        root = one(e for e in gateway if e["trace_id"] == tid and e["event"] == "mcp.gateway.receive")
        assert root["span_id"] == row["span_id"]
        remote = one(r for r in row["upstreams"] if r["method"] == "tools/call")
        assert remote["submitted"] and remote["http_status"] == 200
        branch = one(e for e in gateway if e["trace_id"] == tid and e["span_id"] == remote["span_id"])
        assert branch["event"] == "mcp.upstream.request" and branch["parent_span_id"] == root["span_id"]
        accept = one(e for e in upstream if e["trace_id"] == tid and e.get("parent_span_id") == branch["span_id"])
        assert accept["event"] == "mcp.server.receive" and accept["attributes"]["mcp.method"] == "tools/call"
        execute = one(e for e in upstream if e["trace_id"] == tid and e["event"] == "mcp.tool.execute")
        assert execute["parent_span_id"] == accept["span_id"] and execute["attributes"]["mcp.tool.name"] == row["tool"].split("__")[1]
        data = accept["attributes"]["observation"]
        assert data["node"] == "gateway" and data["provenance"] == "observed"
        assert all(data[k] == v for k,v in row["summary"].items())
        results.append(dict(tool=row["tool"],trace_id=tid,http_status=row["http_status"],observed=data))
    assert [e["observed"]["observed_at_ms"] for e in results] == [1797304425817,1797304425839,1797304588628]
    assert [e["observed"].get("elapsed_us") for e in results] == [None,403,432]
    assert results[0]["observed"]["metrics"] == dict(mcpguard_proxy_active_requests=1,mcpguard_proxy_queued_requests=0,
            mcpguard_upstream_requests=1,mcpguard_reactor_timer_lag_peak_us=68956)
    return dict(verified=True,tools_per_turn=[0,2,1],epoch=a["epoch"],business=results,
                scope="ZCode desktop, full desktop screenshots manually checked, local HTTP and HTTPS observations")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    print(json.dumps(verify(),indent=2))
