"""Verify preloaded static assets, loopback Host, and same-origin control authentication."""
import argparse
import json
from contextlib import closing
from http.client import HTTPConnection
import socket
import subprocess
from pathlib import Path
import sys
import tempfile

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, request
from u3_fault_snapshot import write
from u3_registry import TOKEN
from u3_snapshot import HeldCatalog, rpc, wait_for
from u8_roles_audit import READER


def read(port, path, *, host=None, origin=None, token=None, method="GET"):
    headers = {}
    if host:
        headers["Host"] = host
    if origin:
        headers["Origin"] = origin
    if token:
        headers["Authorization"] = "Bearer " + token
    with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()


def scenario(binary, root, upstream, assets, chrome=None, profile=None):
    first, candidate = root / "start.json", root / "candidate.json"
    write(first, upstream, "A", "F1", [])
    write(candidate, upstream, "B", "F2", [{
        "id": "web_demo", "direction": "request", "injectionPoint": "pre_request",
        "tool": "reader__search", "requestId": "demo", "action": "http", "value": 503,
    }])
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    evidence = root / "evidence"
    evidence.mkdir()
    for name in ("workflow", "trace", "experiments"):
        (evidence / (name + ".json")).write_text(json.dumps({"fixture_key": name}), encoding="utf-8")
    env = {**env_for("", "on"), "MCPGUARD_ADMIN_EVIDENCE": str(evidence), "MCPGUARD_ROUTE_CONFIG": str(first),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(root / "routes.db"),
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "MCPGUARD_ADMIN_READ_TOKEN": READER, "MCPGUARD_ADMIN_WEB_ROOT": str(assets),
           "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN}
    env.pop("MCPGUARD_FAULT_CONFIG")
    with gateway_process(binary, env=env) as data:
        status, headers, body = read(admin, "/")
        assert status == 200 and body == (assets / "index.html").read_bytes()
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        for path in ("/assets/main.js", "/assets/main.css"):
            assert read(admin, path)[2] == (assets / path[1:]).read_bytes()
        assert read(admin, "/assets/unknown.js")[0] == 401
        status, _, icon = read(admin, "/favicon.ico")
        assert status == 204 and not icon
        assert read(admin, "/favicon.ico", host="invalid.local")[0] == 403
        assert read(admin, "/favicon.ico", method="POST")[0] == 401
        assert read(admin, "/", host="invalid.local")[0] == 403
        assert read(data, "/")[0] == 404
        assert read(admin, "/state")[0] == 401
        assert read(admin, "/evidence")[0] == 401
        assert request(admin, "/evidence", token=READER)[1]["trace"]["fixture_key"] == "trace"
        local = f"http://127.0.0.1:{admin}"
        assert read(admin, "/reload", origin="http://invalid.local", token=ADMIN, method="POST")[0] == 403
        assert read(admin, "/reload", origin=local, token=READER, method="POST")[0] == 403
        assert rpc(data, "tools/call", "demo", TOKEN)[:2] == (200, "A")
        assert read(admin, "/reload", origin=local, token=ADMIN, method="POST")[0] == 202
        wait_for(lambda: request(admin, "/state", token=READER)[1]["config_version"] == "B")
        state = request(admin, "/state", token=READER)[1]
        assert state["role"] == "reader" and state["fault_rule_version"] == "F2"
        assert state["evidence_available"] is True
        assert rpc(data, "tools/call", "demo", TOKEN)[:2] == (503, "B")
        assert rpc(data, "tools/call", "other", TOKEN)[:2] == (200, "B")
        assert read(admin, "/faults/stop", origin=local, token=ADMIN, method="POST")[0] == 202
        wait_for(lambda: request(admin, "/state", token=READER)[1]["faults_stopped"])
        assert rpc(data, "tools/call", "demo", TOKEN)[:2] == (200, "B")
        if chrome:
            dom = subprocess.check_output([chrome, "--headless", "--disable-gpu", "--disable-background-networking",
                                           "--no-first-run", "--user-data-dir=" + profile, "--dump-dom",
                                           "--virtual-time-budget=5000", local], timeout=20)
            assert "连接管理端口" in dom.decode("utf-8"), dom[-300:]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway")
    parser.add_argument("assets", type=Path, nargs="?")
    parser.add_argument("--chrome")
    parser.add_argument("--profile")
    args = parser.parse_args()
    if bool(args.chrome) != bool(args.profile) or (args.chrome and not args.assets):
        parser.error("Browser smoke requires built assets, a Chrome executable and a test profile")
    with tempfile.TemporaryDirectory() as directory, documents_server(HeldCatalog) as upstream:
        root = Path(directory)
        if args.assets:
            assets = args.assets.resolve()
        else:
            assets = root / "web"
            (assets / "assets").mkdir(parents=True)
            for filename in ("index.html", "assets/main.js", "assets/main.css"):
                (assets / filename).write_text("test asset", encoding="utf-8")
        scenario(args.gateway, root, upstream, assets, args.chrome, args.profile)
    print("Preloaded assets, read-only roles, Host and same-origin management passed")
