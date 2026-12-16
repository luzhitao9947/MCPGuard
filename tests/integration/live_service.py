"""Wire-level checks for the persistent service. These are not ZCode sessions."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from http.client import HTTPSConnection
import json
from pathlib import Path
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import time

from u2_interop import initialize, call, opening, rpc, run_tool
from agents.deterministic import exchange, message
from u3_admin import request
from u8_experiments import post, until

ROOT = Path(__file__).resolve().parents[2]
SAMPLE, PROBE = "metrics__sample", "diagnostics__probe"


def ports():
    with ExitStack() as stack:
        listeners = [stack.enter_context(closing(socket.socket())) for _ in range(4)]
        for sock in listeners:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in listeners]


def read_json(path):
    return json.loads(path.read_bytes())


def rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()] if path.exists() else []


@contextmanager
def running(command, base):
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 35)[0]
            meta = json.loads(proc.stdout.readline())
            assert meta["pid"] == proc.pid and read_json(base / "current.json") == meta
            run = Path(meta["directory"])
            assert run.parent == base and not (run / "upstream.key").exists()
            yield meta, run
        finally:
            proc.terminate()
            assert proc.wait(timeout=12) == 0
    assert not (base / "current.json").exists()


def check(binary, base):
    port, admin, metrics, probe = ports()
    command = [sys.executable, "-B", "-m", "tools.live", "--gateway", str(binary), "--state-dir", str(base),
               "--port", str(port), "--admin-port", str(admin), "--metrics-port", str(metrics), "--probe-port", str(probe)]
    tokens = [base / name for name in ("data.token", "admin.token", "reader.token")]
    result = {"scope": "scripted local HTTP, not ZCode", "gateway_sha256": sha256(binary.read_bytes()).hexdigest()}
    with running(command + ["--enroll"], base) as (first, run1):
        data, writer, reader = (p.read_text().strip() for p in tokens)
        assert len({data, writer, reader}) == 3 and all(p.stat().st_mode & 0o777 == 0o600 for p in tokens)
        assert [r["attributes"]["mcp.method"] for r in rows(run1 / "upstream.jsonl")] == ["tools/list"] * 2
        boot = request(admin, "/calls", token=reader)[1]["calls"]
        assert [(r["method"], r["request_id"]) for r in boot] == [("tools/list", "live-initial-enrollment")]
        assert call(port, opening())[0] == 404
        assert request(admin, "/state", token=data)[0] == 401
        assert request(admin, "/experiments", token=reader)[0] == 404
        assert request(admin, "/state", token=reader)[1]["live_calls"]
        duplicate = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=15)
        assert duplicate.returncode != 0 and b"already in use" in duplicate.stderr
        assert read_json(base / "current.json") == first
        # A direct connection cannot execute or discover the private upstream, even with a data token.
        trusted = ssl.create_default_context(cafile=str(run1 / "upstream.pem"))
        for service in (metrics, probe):
            with closing(HTTPSConnection("127.0.0.1", service, context=trusted, timeout=3)) as conn:
                conn.request("POST", "/mcp", b"{}", {"Authorization": "Bearer " + data})
                assert conn.getresponse().status == 401
        auth = {"Authorization": "Bearer " + data}
        assert exchange(port, message("tools/list", 3), {"Authorization": "Bearer " + reader})[0] == 401
        code, listing = exchange(port, message("tools/list", 4), auth)
        assert code == 200 and {tool["name"] for tool in listing["result"]["tools"]} == {SAMPLE, PROBE}
        for tool in listing["result"]["tools"]:
            assert tool["inputSchema"]["properties"]["node"]["enum"] == ["gateway"]
        # No browser is connected while these calls execute.
        for name in (SAMPLE, PROBE):
            code, reply = exchange(port, message("tools/call", "check-" + name, name=name, arguments={"node": "gateway"}), auth)
            outcome = reply["result"]["structuredContent"]
            assert code == 200 and outcome["provenance"] == "observed"
            assert json.loads(reply["result"]["content"][0]["text"]) == outcome
            if name == SAMPLE:
                assert len(outcome["metrics"]) == 4
            else:
                assert outcome["tcp_status"] == "connected"
        feed = request(admin, "/calls", token=reader)[1]
        executed = [c for c in feed["calls"] if c["method"] == "tools/call"]
        assert len(executed) == 2 and all(c["http_status"] == 200 for c in executed)
        result["modern"] = {"epoch": first["epoch"], "traces": [c["trace_id"] for c in executed],
                            "direct_upstreams": [401, 401], "reader_at_data": 401, "initial_lists_only": True}
    upstream = rows(run1 / "upstream.jsonl")
    for item in executed:
        matches = [r for r in upstream if r["trace_id"] == item["trace_id"] and r["event"] == "mcp.server.receive"
                   and r["attributes"]["mcp.method"] == "tools/call"]
        assert len(matches) == 1 and matches[0]["attributes"]["observation"]["provenance"] == "observed"
        assert matches[0]["parent_span_id"] in {s["span_id"] for s in item["upstreams"]}
    repeat = subprocess.run(command + ["--enroll"], cwd=ROOT, capture_output=True, timeout=15)
    assert repeat.returncode != 0 and b"first setup" in repeat.stderr
    result["startup_rejections"] = ["duplicate-owner", "repeat-enrollment"]
    for role, endpoint in (("data", port), ("admin", admin), ("metrics", metrics), ("diagnostics", probe)):
        with closing(socket.socket()) as blocked:
            blocked.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocked.bind(("127.0.0.1", endpoint))
            blocked.listen()
            conflict = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=35)
            message_part = f"Unable to bind loopback listener ({role}) 127.0.0.1:{endpoint}"
            assert conflict.returncode != 0 and message_part.encode() in conflict.stderr, conflict.stderr
            assert not conflict.stdout and not (base/"current.json").exists()
            assert blocked.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        result["startup_rejections"].append(f"occupied-{role}-port")
    with running(command + ["--legacy", "--revision", "2"], base) as (second, run2):
        assert first["epoch"] != second["epoch"]
        assert [p.read_text().strip() for p in tokens] == [data, writer, reader]
        assert not rows(run2 / "upstream.jsonl")
        assert request(admin, "/calls", token=reader)[1]["calls"] == []
        assert call(port, opening(), token=writer)[0] == 401
        session = initialize(port, token=data)
        def wire(msg):
            return call(port, msg, token=data, session=session)
        code, _, listing = wire(rpc("tools/list", "rediscover"))
        assert code == 200 and [t["name"] for t in listing["result"]["tools"]] == [SAMPLE]
        code, _, denied = wire(run_tool("before", PROBE, node="gateway"))
        assert code == 403 and denied["error"]["data"]["reason"] == "definition_quarantined"
        def pending():
            values = request(admin, "/pins", token=reader)[1]
            return next((r for r in values if r["tool"] == PROBE and r.get("pending")), None)
        pin = until(pending)
        pair = request(admin, "/evidence", token=reader)[1]["experiments"]["live_definitions"][PROBE]
        assert pair["baseline"]["digest"] == pin["approved"] != pin["pending"] == pair["current_digest"]
        assert set(pin["changed_sections"]) == {"description", "inputSchema"}, pin
        limits = [spec["inputSchema"]["properties"]["node"]["maxLength"]
                  for spec in (pair["baseline"]["definition"], pair["current"])]
        assert limits == [48, 16]
        payload = {"tool": PROBE, "digest": pin["pending"]}
        assert post(admin, "/approve", payload, reader)[0] == 403
        def accept():
            code, receipt = post(admin, "/approve", payload, writer)
            assert code in (202, 409)
            return receipt if code == 202 else None
        receipt = until(accept)
        assert receipt["control_epoch"] == second["epoch"]
        def applied():
            state = request(admin, "/state", token=reader)[1]
            assert state["control_epoch"] == receipt["control_epoch"]
            if state["completed"] == receipt["ticket"]:
                assert state["result"] == "published"
                return True
        until(applied)
        assert not [r for r in rows(run2 / "upstream.jsonl") if r["event"] == "mcp.tool.execute"]
        code, _, reply = wire(run_tool("after", PROBE, node="gateway"))
        assert code == 200 and reply["result"]["structuredContent"]["tcp_status"] == "connected"
        feed = request(admin, "/calls", token=reader)[1]
        calls = [c for c in feed["calls"] if c["method"] == "tools/call"]
        assert [c["http_status"] for c in calls] == [403, 200]
        assert calls[0]["trace_id"] != calls[1]["trace_id"]
        assert [c["request_id"] for c in calls] == ["before", "after"]
        result["legacy"] = {"limits": limits, "reader_approve": 403, "approval": receipt, "probe_calls": calls,
                            "visible_while_pending": [SAMPLE], "automatic_retries": 0}
    with running(command + ["--legacy", "--revision", "2"], base) as (third, run3):
        assert third["epoch"] not in [first["epoch"], second["epoch"]]
        assert not rows(run3 / "upstream.jsonl")
        status, answer = exchange(port, message("tools/list", "persisted"), auth)
        assert status == 200 and {tool["name"] for tool in answer["result"]["tools"]} == {SAMPLE, PROBE}
        result["restart"] = {"epoch": third["epoch"], "pins_preserved": True, "idle_calls": 0}
    for endpoint in (port, admin, metrics, probe):
        with closing(socket.socket()) as sock:
            assert sock.connect_ex(("127.0.0.1", endpoint)) != 0
    for secret in (data, writer, reader):
        assert secret not in json.dumps(result)
        assert not any(secret.encode() in p.read_bytes() for p in base.glob("run-*/*.json*"))
    return result


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir()
    with tempfile.TemporaryDirectory() as directory:
        report = check(args.gateway.resolve(strict=True), Path(directory))
    (args.output / "verified.json").write_text(json.dumps(report, indent=2) + "\n")
    print("Verified real loopback traffic with scripted modern and legacy clients, separate roles, TLS, denial, approval and restart.")
