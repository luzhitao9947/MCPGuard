"""Real loopback clients for passive monitoring. These are not ZCode sessions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
from threading import Event

from m1 import documents_server, gateway_process
from m4 import env_for
from agents.deterministic import VERSION, exchange, message
from servers.catalog_fixture import CatalogFixture
from servers.network_diagnostics import COUNTERS, DiagnosticServer, MeasurementHandler
from u2_interop import call, initialize, rpc, run_tool
from u3_admin import ADMIN, finish, request
from u3_registry import TOKEN, entry, publish
from u7_diagnosis_workflow import running
from u8_experiments import post, until
from u8_roles_audit import READER
from u8_web import read


AUTH = {"Authorization": "Bearer " + TOKEN}


class ObservedCatalog(CatalogFixture):
    def dispatch(self, req):
        if req["method"] == "tools/call":
            mode = req["params"]["arguments"]["label"]
            if mode == "hold":
                self.server.entered.set()
                self.server.release.wait(4)
                return
            if mode == "error":
                self.reply(req["id"], result={"content": [], "isError": True})
                return
            if mode == "busy":
                self.reply(req["id"], error={"code": -32603, "message":"private-label"}, status=503)
                return
            if mode == "auth":
                self.reply(req["id"], error={"code": -32603, "message":"private-label",
                           "data":{"reason":"invalid_token"}}, status=401)
                return
        super().dispatch(req)


def terminal_cases(port, admin, catalog):
    def case(i, action):
        return message("tools/call", i, name="catalog__inspect", arguments={"label":action})
    code, answer = exchange(port, case(1,"error"), AUTH)
    assert code == 200 and answer["result"]["isError"]
    assert exchange(port, case(2,"busy"), AUTH)[0] == 503
    assert exchange(port, case(3,"private-label"), AUTH)[0] == 403
    assert exchange(port, message("ping",TOKEN), AUTH)[0] == 200
    with closing(HTTPConnection("127.0.0.1",port,timeout=3)) as held:
        held.request("POST","/mcp",json.dumps(case(4,"hold")),
                     {**AUTH, "Content-Type":"application/json", "Accept":"application/json, text/event-stream",
                      "MCP-Protocol-Version":VERSION, "Mcp-Method":"tools/call","Mcp-Name":"catalog__inspect"})
        assert catalog.entered.wait(3)
        assert get(admin)["latest"] == 4
    try:
        rows = until(lambda: p["calls"] if (p:=get(admin))["latest"] == 5 else None)
    finally:
        catalog.release.set()
    assert [r["outcome"] for r in rows] == ["tool_error","http_error","denied","success","interrupted"], rows
    assert rows[1]["http_status"] == rows[1]["upstreams"][-1]["http_status"] == 503
    assert rows[2]["reason"] == "invalid_tool_arguments"
    assert rows[3]["request_id"] is None
    assert rows[-1]["upstreams"][-1]["result"] == "cancelled"
    assert exchange(port, case(5,"auth"))[0] == 401
    assert exchange(port, case(6,"auth"), AUTH)[0] == 401
    catalog.entered, catalog.release = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(exchange, port, case(7,"hold"), AUTH)
        try:
            assert catalog.entered.wait(3)
            assert finish(admin,"/revoke","published")["revoked_tools"] == 1
            status, reply = held.result(timeout=2)
            assert status == 403 and reply["error"]["data"]["reason"] == "tool_revoked"
        finally:
            catalog.release.set()
    rows = get(admin)["calls"]
    local, upstream, revoked = rows[-3:]
    assert local["outcome"] == "auth_error" and local["reason"] == "invalid_token" and not local["upstreams"]
    assert upstream["http_status"] == upstream["upstreams"][-1]["http_status"] == 401
    assert revoked["upstreams"][-1]["result"] == "cancelled"
    assert (upstream["outcome"], upstream["reason"], revoked["outcome"], revoked["decision"], revoked["reason"]) == (
        "http_error", None, "denied", "DENY", "tool_revoked"), (upstream, revoked)
    return rows


def get(admin, epoch=None, after=0):
    path = f"/calls?epoch={epoch}&after={after}" if epoch else "/calls"
    status, headers, raw = read(admin, path, token=READER)
    assert status == 200 and headers["Cache-Control"] == "no-store" and len(raw) <= 65536, status
    assert all(secret.encode() not in raw for secret in (TOKEN, ADMIN, READER, "private-label"))
    page = json.loads(raw)
    assert len(page["calls"]) <= 16 and len(page["epoch"]) == 32
    assert not page["dropped"]
    assert [r["seq"] for r in page["calls"]] == list(range(page["next"] - len(page["calls"]) + 1, page["next"] + 1))
    return page


def pin(admin, tool):
    return until(lambda: next((p for p in request(admin, "/pins", token=READER)[1]
                               if p["tool"] == tool and p["pending"]), None), limit=5)


def approve(admin, epoch, row):
    payload = {"tool":row["tool"], "digest":row["pending"]}
    assert post(admin, "/approve", payload, READER)[0] == 403
    def submit():
        code, receipt = post(admin, "/approve", payload, ADMIN)
        assert code in (409, 202), code
        return receipt if code == 202 else None
    receipt = until(submit)
    view = until(lambda: s if (s := request(admin, "/state")[1])["completed"] == receipt["ticket"] else None)
    assert receipt["control_epoch"] == view["control_epoch"] == epoch and view["result"] == "published"
    return receipt["ticket"]


def exercise(binary, root):
    route, variant, policy = (root/name for name in ("routes.json", "variant", "policy.json"))
    variant.write_text("stable\n")
    policy.write_text('{"rules":[]}')
    (root/"revoke.json").write_text('["catalog__inspect"]')
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG":str(route), "MCPGUARD_ROUTE_RELOAD":str(route),
           "MCPGUARD_ROUTE_STATE":str(root/"state.sqlite"), "MCPGUARD_ADMIN_PORT":str(admin),
           "MCPGUARD_ADMIN_TOKEN":ADMIN, "MCPGUARD_ADMIN_READ_TOKEN":READER, "MCPGUARD_TOKEN":TOKEN,
           "MCPGUARD_SECURITY":"full", "MCPGUARD_POLICY":str(policy), "MCPGUARD_PIN_HISTORY":"on",
           "MCPGUARD_LEGACY":"on", "MCPGUARD_BASELINES":str(root/"pins.db"), "MCPGUARD_METRICS":"on",
           "MCPGUARD_TRACE_LOG":str(root/"gateway.jsonl"), "MCPGUARD_REVOKE":str(root/"revoke.json")}
    with ExitStack() as stack:
        target = stack.enter_context(documents_server(MeasurementHandler))
        catalog = ThreadingHTTPServer(("127.0.0.1", 0), ObservedCatalog)
        catalog.entered, catalog.release = Event(), Event()
        catalog.variant_file = variant
        stack.enter_context(running(catalog))
        metric = stack.enter_context(running(DiagnosticServer(0, "metrics", "gateway", token=TOKEN)))
        tcp = stack.enter_context(running(DiagnosticServer(0, "active", "gateway", target=target)))
        publish(route, entry("metrics",metric.server_port,"sample"), entry("diagnostics",tcp.server_port,"probe"),
                entry("catalog",catalog.server_port,"inspect"))
        with gateway_process(binary, env=env):
            assert not request(admin,"/state")[1]["live_calls"]
            assert request(admin,"/calls")[0] == 404

        env["MCPGUARD_LIVE_CALLS"] = "on"
        with gateway_process(binary, env=env) as port:
            metric.target = port
            state = request(admin,"/state")[1]
            epoch = state["control_epoch"]
            assert state["live_calls"] and not state["experiments_available"] and not get(admin)["calls"]
            assert read(port, "/metrics",token=TOKEN)[0] == 200
            assert read(port, "/calls",token=TOKEN)[0] == 404
            assert read(admin,"/calls",token=TOKEN)[0] == 401
            assert read(admin,"/calls")[0] == 401
            assert read(admin,"/calls",token=READER,method="POST")[0] == 405
            assert read(admin,"/calls",token=READER,origin="http://invalid.local")[0] == 403
            assert not get(admin)["calls"]
            assert exchange(port,message("tools/list","auth-denied"))[0] == 401
            assert exchange(port,message("server/discover",2),AUTH)[0] == 200
            assert exchange(port,message("tools/list","enroll"),AUTH)[1]["result"]["tools"] == []
            for name in ("metrics__sample","diagnostics__probe","catalog__inspect"):
                approve(admin, epoch, pin(admin, name))
            status, answer = exchange(port,message("tools/list","visible"),AUTH)
            assert status == 200
            names = [t["name"] for t in answer["result"]["tools"]]
            assert set(names) == {"metrics__sample","diagnostics__probe","catalog__inspect"}
            result = exchange(port,message("tools/call","metrics",name="metrics__sample",arguments={"node":"gateway"}),AUTH)
            assert result[0] == 200
            values = result[1]["result"]["structuredContent"]["metrics"]
            assert set(values) == set(COUNTERS)
            session = initialize(port, token=TOKEN)
            assert call(port,rpc("tools/list",3),session=session,token=TOKEN)[0] == 200
            reply = call(port, run_tool(4,"diagnostics__probe",node="gateway"),session=session,token=TOKEN)
            assert reply[0] == 200
            tcp_data = reply[2]["result"]["structuredContent"]
            assert tcp_data["tcp_status"] == "connected"
            def inspect():
                return exchange(port,message("tools/call","same",name="catalog__inspect",arguments={"label":"unit"}),AUTH)
            assert inspect()[0] == 200
            variant.write_text("schema\n")
            code, rejected = inspect()
            assert code == 403 and rejected["error"]["data"]["reason"] == "definition_quarantined"
            latest = pin(admin,"catalog__inspect")
            assert latest["changed_sections"] == ["inputSchema"], latest
            approval = approve(admin,epoch,latest)
            assert inspect()[1]["result"]["structuredContent"]["variant"] == "schema"
            page = get(admin)
            rows = page["calls"]
            assert page["latest"] == page["next"] == 12 and len(rows) == 12, page
            assert rows[0]["outcome"] == "auth_error" and not rows[0]["request_id"] and not rows[0]["method"]
            assert rows[2]["decision"] == "DENY" and rows[2]["summary"]["names"] == []
            assert rows[3]["summary"]["names"] == names and rows[4]["summary"]["metrics"] == values
            assert [r["method"] for r in rows[5:9]] == ["initialize","notifications/initialized","tools/list","tools/call"]
            assert all(r["protocol"] == "legacy" for r in rows[5:9])
            assert rows[8]["summary"] == {k:tcp_data[k] for k in ("elapsed_us","tcp_status")}
            assert rows[8]["request_id"] == "4" and rows[8]["id_type"] == "number"
            assert [r["outcome"] for r in rows[-3:]] == ["success","denied","success"]
            assert [r["http_status"] for r in rows[-3:]] == [200,403,200]
            assert len({r["trace_id"] for r in rows[-3:]}) == 3
            assert rows[-2]["reason"] == "definition_quarantined"
            assert all(r["request_id"] == "same" and r["summary"] is None for r in rows[-3:])
            assert not get(admin,epoch,12)["calls"]
            for bad in ("", "after=0", "epoch=x&after=0", f"epoch={epoch}&after=13", f"epoch={epoch}&after=-2",
                        f"epoch={epoch}&after=0&after=1", f"epoch={epoch}&after=9007199254740992"):
                assert request(admin,"/calls?"+bad)[0] == 400, bad

            # A reader stops consuming before a burst. Request numbers never depend on observers.
            with closing(socket.create_connection(("127.0.0.1", admin),timeout=2)) as stalled:
                stalled.sendall(f"GET /calls HTTP/1.1\r\nHost: 127.0.0.1:{admin}\r\nAuthorization: Bearer {READER}\r\n\r\n".encode())
                with ThreadPoolExecutor(max_workers=4) as pool:
                    def ping(i):
                        return exchange(port,message("ping",i),AUTH)[0]
                    assert list(pool.map(ping,range(140))) == [200] * 140
            page = get(admin,epoch,12)
            assert page["latest"] == 152 and page["capacity"] == 128 and page["lost"] == 12 and page["oldest"] == 25
            recorded = []
            while True:
                recorded.extend(page["calls"])
                if not page["more"]:
                    break
                page = get(admin,epoch,page["next"])
                assert page["lost"] == 0
            assert len(recorded) == 128 and len({r["request_id"] for r in recorded}) == 128
            assert get(admin)["calls"] == recorded[-16:]
            rejected_rpc = call(port,rpc("ping",5,task={}),session=session,token=TOKEN)
            assert rejected_rpc[0] == 200 and rejected_rpc[2]["error"]["code"] == -32602
            assert exchange(port,message("tools/call","bad-header",name="diagnostics__probe",
                                         arguments={"node":"gateway"}),{**AUTH,"Mcp-Name":"wrong"})[0] == 400
            failures = get(admin,epoch,152)["calls"]
            assert failures[0]["outcome"] == "rpc_error" and failures[0]["rpc_code"] == -32602, failures[0]
            assert failures[1]["method"] == "tools/call" and failures[1]["rpc_code"] == -32020
            assert failures[1]["tool"] == "diagnostics__probe"
            assert failures[1]["outcome"] == "http_error" and not failures[1]["upstreams"]

        # Join the exported IDs to the real independently recorded audit log after shutdown.
        events = [json.loads(line) for line in (root/"gateway.jsonl").read_bytes().splitlines()]
        for row in rows:
            group = [e for e in events if e["trace_id"] == row["trace_id"]]
            assert any(e["event"] == "mcp.gateway.receive" and e["span_id"] == row["span_id"] for e in group)
            assert {e["span_id"] for e in group if e["event"] == "mcp.upstream.request"} == {u["span_id"] for u in row["upstreams"]}
        with gateway_process(binary, env=env) as restarted:
            reset = get(admin,epoch,154)
            assert reset["epoch"] != epoch and reset["reset"] and not reset["calls"] and not reset["next"]
            terminals = terminal_cases(restarted,admin,catalog)
    return {"client":"Python loopback test", "gateway_sha256":sha256(Path(binary).read_bytes()).hexdigest(),
            "epoch":epoch, "retained":len(recorded),"missed":12,"next_instance":reset,"approval":approval,
            "comparison":latest,"checked_records":rows, "invalid_calls":failures, "terminals":terminals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        print(json.dumps(exercise(args.gateway,Path(temp)),indent=2))
