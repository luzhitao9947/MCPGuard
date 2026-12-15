"""Offline arithmetic and consistency checks for the isolated concurrent capture."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys

def verify(d):
    def read(name):
        return json.loads((d/(name+".json")).read_bytes())
    inputs, summary, first, pages, pings, tools, roots, upstream = map(read,
        ("inputs","summary","before","pages","ping","business","gateway","upstream"))
    assert sha256(Path(__file__).with_name("measure.py").read_bytes()).hexdigest()==inputs["runner"]
    assert inputs["binary"]=="f8fa15661a431a5019bf3c3e2c2f0d5bdb200889d93ca4317dfedd2b2cc27dca"
    assert summary["process_exit"]==0 and set(summary["released_ports"])==set(inputs["ports"].values())
    assert all(r["status"]==200 and r["rpc_id"]==r["id"] and r["result"] and r["start_ns"]<r["end_ns"] for r in tools+pings)
    assert len(pings)==140 and {r["id"] for r in pings}=={f"c{i}-{j:02d}" for i in range(1,5) for j in range(1,36)}
    assert Counter(p["client"] for p in pings)=={i:35 for i in range(1,5)}
    assert all(p["method"]=="ping" and p["reading"] is None for p in pings)
    assert len({r["id"] for r in tools})==len(tools)==len(roots)==len(upstream)==4
    assert not first["lost"] and not first["dropped"] and first["next"]==first["latest"]
    invalid,=[c for c in first["calls"] if c["http_status"]==401]
    assert invalid["outcome"]=="auth_error" and invalid["decision"]=="DENY" and not invalid["upstreams"]
    calls={c["request_id"]:c for c in first["calls"] if c["method"]=="tools/call"}
    assert len({v["trace_id"] for v in calls.values()})==len(calls)==4
    local=min(r["start_ns"] for r in tools)
    origin=min(int(r["start_unix_ns"]) for r in roots)
    spans=[]
    for req in tools:
        obs=calls[req["id"]]
        root,=[r for r in roots if r["trace_id"]==obs["trace_id"]]
        receipt,=[r for r in upstream if r["trace_id"]==obs["trace_id"]]
        assert obs["span_id"]==root["span_id"] and obs["tool"]==req["tool"]
        assert not root["failed"] and not receipt["failed"] and obs["decision"]=="ALLOW"
        assert obs["http_status"]==root["attributes"]["http.response.status_code"]==200
        assert obs["outcome"]=="success" and receipt["attributes"]["observation"]==req["reading"]
        remote,=[u for u in obs["upstreams"] if u["method"]=="tools/call"]
        assert receipt["parent_span_id"]==remote["span_id"] and remote["submitted"] and remote["http_status"]==200
        assert all(req["reading"][k]==v for k,v in obs["summary"].items())
        bit,=[t for t in summary["tools"] if t["id"]==req["id"]]
        assert bit["gateway_us"]==obs["duration_us"] and bit["client_us"]==(req["end_ns"]-req["start_ns"])//1000
        assert bit["started_us"]==(req["start_ns"]-local)//1000
        start=int(root["start_unix_ns"])-origin
        spans.append(dict(id=req["id"],client_start_ns=req["start_ns"]-local,client_stop_ns=req["end_ns"]-local,
                          gateway_root_start_ns=start,gateway_root_stop_ns=start+root["duration_us"]*1000,
                          gateway_root_us=root["duration_us"],calls_us=obs["duration_us"]))
    def common(prefix):
        return min(r[prefix+"_stop_ns"] for r in spans)-max(r[prefix+"_start_ns"] for r in spans)
    assert common("gateway_root")//1000==summary["gateway_overlap_us"]
    assert common("client")//1000==summary["clients_overlap_us"]
    assert len(pages)==8 and all(len(p["calls"])==16 and p["epoch"]==first["epoch"] and not p["reset"] and not p["dropped"] for p in pages)
    latest=first["latest"]+len(pings)
    head=latest-127
    for i,pg in enumerate(pages):
        assert pg["oldest"]==head and pg["latest"]==latest and pg["capacity"]==128 and pg["more"]==(i<7)
        assert pg["lost"]==(head-first["latest"]-1 if i==0 else 0)
        assert pg["next"]==head+16*(i+1)-1
    seen=[r for pg in pages for r in pg["calls"]]
    assert [r["seq"] for r in seen]==list(range(head,latest+1))
    assert all(r["method"]=="ping" and r["http_status"]==200 and r["outcome"]=="success" for r in seen)
    assert len({r["request_id"] for r in seen})==128 and len({r["trace_id"] for r in seen})==128
    missing=sorted({r["id"] for r in pings}-{r["request_id"] for r in seen})
    assert len(missing)==summary["lost"]==12
    return {"matched_business":len(spans),"intervals":spans,"root_overlap_ns":common("gateway_root"),
            "client_overlap_ns":common("client"),"ping_per_client":35,"ping_acks":len(pings),
            "first_retained":head,"last_retained":latest,"overwritten_by_client_id":missing}

if __name__=="__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    print(json.dumps(verify(Path(sys.argv[1])),indent=2))
