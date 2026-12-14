"""Stop a pending delay and persist experiment shutdown through the management API."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import sys
import tempfile
import time

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_admin import ADMIN, finish, request
from u3_approval_worker import metric
from u3_registry import TOKEN
from u3_registry_live import write
from u3_snapshot import HeldCatalog, reset_catalog, rpc, wait_for
from u8_roles_audit import READER


def scenario(binary, root, upstream):
    reset_catalog()
    initial, candidate, database, fault_file = (
        root / name for name in ("start.json", "next.json", "routes.db", "faults.json"))
    write(initial, upstream, "A", "C1", ["search", "summary"])
    write(candidate, upstream, "B", "C1", ["search", "summary"])
    fault_file.write_text(json.dumps({"rules": [
        {"id": "hold_fault", "requestId": "delay", "direction": "response", "action": "delay", "value": 3000},
        {"id": "later_fault", "requestId": "next", "direction": "response", "action": "http", "value": 503},
    ]}), encoding="utf-8")
    with closing(socket.socket()) as reserve:
        reserve.bind(("127.0.0.1", 0))
        admin = reserve.getsockname()[1]
    env = {**env_for(fault_file), "MCPGUARD_ROUTE_CONFIG": str(initial),
           "MCPGUARD_ROUTE_RELOAD": str(candidate), "MCPGUARD_ROUTE_STATE": str(database),
           "MCPGUARD_ADMIN_PORT": str(admin), "MCPGUARD_ADMIN_TOKEN": ADMIN,
           "MCPGUARD_ADMIN_READ_TOKEN": READER, "MCPGUARD_METRICS": "on", "MCPGUARD_TOKEN": TOKEN}
    with gateway_process(binary, env=env) as port, ThreadPoolExecutor(1) as pool:
        assert request(admin, "/state", token=READER)[1]["upstreams"][0]["tools"][0]["name"] == "reader__search"
        assert request(admin, "/audit", token=READER)[1] == []
        assert request(admin, "/faults/stop", "POST", READER)[0] == 403
        assert rpc(port, "tools/call", "next", TOKEN)[0] == 503
        delayed = pool.submit(rpc, port, "tools/call", "delay", TOKEN)
        wait_for(lambda: len(HeldCatalog.business) == 2 and metric(port, "mcpguard_upstream_requests") == 0)
        assert not delayed.done()
        started = time.monotonic()
        assert finish(admin, "/faults/stop", "published")["faults_stopped"]
        assert delayed.result(timeout=1)[0] == 200
        assert time.monotonic() - started < 1.5
        assert rpc(port, "tools/call", "next", TOKEN)[0] == 200
        assert request(admin, "/audit", token=READER)[1][0]["operation"] == "stop_faults"
        assert finish(admin, "/reload", "published")["faults_stopped"]
        assert finish(admin, "/rollback", "published")["faults_stopped"]

    with gateway_process(binary, env=env) as port:
        assert request(admin, "/state", token=READER)[1]["faults_stopped"]
        assert [item["operation"] for item in request(admin, "/audit", token=READER)[1]] == [
            "rollback", "reload", "stop_faults"]
        assert rpc(port, "tools/call", "next", TOKEN)[0] == 200


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, documents_server(HeldCatalog) as upstream:
        scenario(sys.argv[1], Path(directory), upstream)
    print("Read-only audit and durable emergency fault stop passed")
