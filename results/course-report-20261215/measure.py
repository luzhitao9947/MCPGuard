"""Isolated short, four-client test of the frozen MCPGuard live gateway."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import platform
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic_ns

ROOT = Path.cwd()
sys.path[:0] = [str(ROOT), str(ROOT / "tests/integration")]
from live_service import ports, running, read_json, rows, SAMPLE, PROBE
from u3_admin import request
from agents.deterministic import exchange, message, VERSION

def save(file, value):
    with file.open("x", encoding="utf8") as f:
        json.dump(value, f, indent=2)
        f.write("\n")

def overlap(items):
    return min(t[1] for t in items) - max(t[0] for t in items)

def ipv4_free(port):
    with closing(socket.socket()) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) != 0

def run(out):
    if not __debug__:
        raise RuntimeError("Assertions required")
    out.mkdir(mode=0o700)
    binary = Path.home()/".cache/mcpguard/zcode-20261214-build/mcpguard"
    digest = sha256(binary.read_bytes()).hexdigest()
    assert digest == "f8fa15661a431a5019bf3c3e2c2f0d5bdb200889d93ca4317dfedd2b2cc27dca"
    names = ("tools/live.py", "tests/integration/live_service.py", "tests/integration/u3_admin.py",
             "agents/deterministic.py", "servers/network_diagnostics.py")
    settings = dict(host="127.0.0.1", protocol=VERSION, platform=platform.release(), python=platform.python_version(),
                    started=datetime.now().astimezone().isoformat(), binary=digest,
                    runner=sha256(Path(__file__).read_bytes()).hexdigest(),
                    source={n:sha256((ROOT/n).read_bytes()).hexdigest() for n in names})
    p=ports()
    assert len(set(p))==4 and set(p).isdisjoint(range(18787,18791)) and all(map(ipv4_free,p))
    data, admin, metric, probe = p
    settings["ports"] = dict(data=data,admin=admin,metrics=metric,diagnostics=probe)
    save(out/"inputs.json", settings)
    with TemporaryDirectory(prefix="course-client-", dir=Path.home()/".cache/mcpguard") as tmp:
        assert subprocess.check_output(["stat","-f","-c","%T",tmp]).strip() == b"ext2/ext3"
        base = Path(tmp)/"private"
        command=[sys.executable,"-B","-m","tools.live","--gateway",str(binary),"--state-dir", str(base),
                 "--port",str(data),"--admin-port",str(admin),"--metrics-port",str(metric),"--probe-port",str(probe),"--enroll"]
        with running(command, base) as (meta, work):
            token=(base/"data.token").read_text().strip()
            reader=(base/"reader.token").read_text().strip()
            auth={"Authorization":"Bearer "+token}
            epoch=meta["epoch"]
            def page(after):
                code,body=request(admin,f"/calls?epoch={epoch}&after={after}",token=reader)
                assert code==200 and not body["reset"] and body["epoch"]==epoch
                return body
            code,listing=exchange(data,message("tools/list","list"),auth)
            assert code==200 and {r["name"] for r in listing["result"]["tools"]}=={SAMPLE,PROBE}
            code,_=exchange(data,message("tools/call","refused",name=PROBE,arguments={"node":"gateway"}),
                            {"Authorization":"Bearer wrong-test-value"})
            assert code==401

            def client_group(count,tools):
                barrier=Barrier(4,timeout=10)
                def series(n):
                    tool=(SAMPLE,PROBE)[n%2]
                    result=[]
                    barrier.wait()
                    for i in range(count):
                        ident=f"c{n+1}-{i+1:02d}"
                        rpc=message("tools/call",ident,name=tool,arguments={"node":"gateway"}) if tools else message("ping",ident)
                        start=monotonic_ns()
                        status,response=exchange(data,rpc,auth)
                        end=monotonic_ns()
                        result.append(dict(client=n+1,id=ident,method=rpc["method"],tool=tool if tools else None,
                                           start_ns=start,end_ns=end,status=status,rpc_id=response.get("id"),
                                           result="result" in response and "error" not in response,
                                           reading=response.get("result",{}).get("structuredContent")))
                    return result
                with ThreadPoolExecutor(max_workers=4) as pool:
                    return sum(pool.map(series,range(4)),[])
            business=client_group(1,True)
            save(out/"business.json",business)
            initial=page(0)
            save(out/"before.json",initial)
            assert all(c["status"]==200 and c["rpc_id"]==c["id"] and c["result"] for c in business)
            matched={r["request_id"]:r for r in initial["calls"] if r["method"]=="tools/call"}
            assert set(matched)=={r["id"] for r in business}
            refusal=[r for r in initial["calls"] if r["http_status"]==401]
            assert len(refusal)==1 and refusal[0]["decision"]=="DENY" and not refusal[0]["upstreams"]
            for c in business:
                v=c["reading"]
                item=matched[c["id"]]
                assert v["provenance"]=="observed" and item["decision"]=="ALLOW" and item["tool"]==c["tool"]
                assert item["outcome"]=="success" and item["http_status"]==200
                if c["tool"]==SAMPLE:assert len(v["metrics"])==4
                else:assert v["tcp_status"]=="connected"

            # Pause /calls. There is no monitoring query during the following 140 requests.
            start_cursor=initial["next"]
            assert not initial["more"] and start_cursor==initial["latest"] and not initial["lost"]
            ping=client_group(35,False)
            save(out/"ping.json",ping)
            pages=[page(start_cursor)]
            while pages[-1]["more"]:
                assert len(pages)<8
                pages.append(page(pages[-1]["next"]))
            save(out/"pages.json",pages)
            retained=[r for pg in pages for r in pg["calls"]]
            assert len(ping)==len({c["id"] for c in ping})==140
            assert all(c["status"]==200 and c["rpc_id"]==c["id"] and c["result"] for c in ping)
            assert pages[0]["latest"]==start_cursor+140 and pages[0]["oldest"]==start_cursor+13
            assert pages[0]["capacity"]==128 and pages[0]["lost"]==12
            assert len(pages)==8 and all(len(pg["calls"])==16 and not pg["dropped"] for pg in pages)
            assert not any(pg["lost"] for pg in pages[1:])
            assert [r["seq"] for r in retained]==list(range(start_cursor+13,start_cursor+141))
            assert all(r["method"]=="ping" and r["http_status"]==200 for r in retained)
            assert len({r["request_id"] for r in retained})==128
            assert {r["request_id"] for r in retained}<={c["id"] for c in ping}
        assert not (base/"current.json").exists() and all(map(ipv4_free,p))
        traces={r["trace_id"] for r in matched.values()}
        terminal=[r for r in rows(work/"gateway.jsonl") if r["trace_id"] in traces and r["event"]=="mcp.gateway.receive"]
        actual=[r for r in rows(work/"upstream.jsonl") if r["trace_id"] in traces and r["event"]=="mcp.server.receive"
                and r["attributes"].get("mcp.method")=="tools/call"]
        assert len(terminal)==len(actual)==len(traces)==4
        for c in business:
            item=matched[c["id"]]
            execution,=[x for x in actual if x["trace_id"]==item["trace_id"]]
            assert execution["attributes"]["observation"]==c["reading"]
            assert execution["parent_span_id"] in [u["span_id"] for u in item["upstreams"] if u["method"]=="tools/call"]
        save(out/"gateway.json",terminal)
        save(out/"upstream.json",actual)
        tools=[dict(id=c["id"],method=c["tool"],started_us=(c["start_ns"]-min(t["start_ns"] for t in business))//1000,
                    client_us=(c["end_ns"]-c["start_ns"])//1000,gateway_us=matched[c["id"]]["duration_us"],
                    value=c["reading"].get("metrics",c["reading"].get("elapsed_us"))) for c in business]
        summary=dict(fixture="Four independently synchronized Python HTTP client threads on WSL loopback",
                     tools=tools,business_servers_verified=len(actual),invalid_http=401,invalid_upstream_requests=0,
                     clients_overlap_us=overlap([(t["start_ns"],t["end_ns"]) for t in business])//1000,
                     gateway_overlap_us=overlap([(int(r["start_unix_ns"]),int(r["start_unix_ns"])+r["duration_us"]*1000)
                                                for r in terminal])//1000,
                     cursor_before=start_cursor,cursor_after=pages[-1]["next"],first_retained=pages[0]["oldest"],
                     valid_ping=len(ping),per_client=35,page_size=16,pages=len(pages),retained=len(retained),lost=pages[0]["lost"],
                     process_exit=0,released_ports=p,ended=datetime.now().astimezone().isoformat())
    assert not Path(tmp).exists()
    save(out/"summary.json",summary)
    print(json.dumps(summary,indent=2))
if __name__=="__main__":
    run(Path(sys.argv[1]))
