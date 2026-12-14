"""Check separately scoped upstream bearer credentials on real verified HTTPS."""
import json
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile

from h5_https import certificate, tls_fixture
from m1 import documents_server, gateway_process
from m4 import env_for
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_snapshot import write_version
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler

LEFT_ENV = "MCPGUARD_UPSTREAM_TOKEN_LEFT"
RIGHT_ENV = "MCPGUARD_UPSTREAM_TOKEN_RIGHT"


class Bearer(DocumentsHandler):
    def read_mcp_request(self):
        value = self.headers.get_all("Authorization")
        if value != ["Bearer " + self.token]:
            type(self).rejected += 1
            self.send_error(401)
            return None
        del self.headers["Authorization"]
        type(self).authorized += 1
        return super().read_mcp_request()


class Left(Bearer):
    authorized = rejected = 0


class Right(Bearer):
    authorized = rejected = 0


def verify(binary, root):
    routes, update, state, policy, pins_db, trace = (root / name for name in
        ("routes.json", "update.json", "state.sqlite", "policy.json", "pins.sqlite", "trace.jsonl"))
    policy.write_text('{"rules":[]}', encoding="utf-8")
    ca = certificate(root, "p5-ca")
    server = certificate(root, "p5-server", "IP:127.0.0.1", ca)
    Left.token, Right.token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    old_left, rotated = Left.token, secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + TOKEN}
    with tls_fixture(server, handler=Left) as left, tls_fixture(server, handler=Right) as right, documents_server() as plain:
        bound = (entry("left", left, https=True, auth_env=LEFT_ENV), entry("right", right, https=True, auth_env=RIGHT_ENV),
                 entry("plain", plain))
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_UPSTREAM_CA": str(ca[0]),
               "MCPGUARD_ROUTE_RELOAD": str(update), "MCPGUARD_ROUTE_STATE": str(state), "MCPGUARD_METRICS": "on",
               "MCPGUARD_TRACE_LOG": str(trace), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
               "MCPGUARD_POLICY": str(policy), "MCPGUARD_BASELINES": str(pins_db),
               LEFT_ENV: Left.token, RIGHT_ENV: Right.token}
        write_version(routes, "A", {**bound[0], "https": False}, *bound[1:])
        rejected = subprocess.run([binary, "0"], env=env, capture_output=True, timeout=20)
        assert rejected.returncode and b"route configuration" in rejected.stderr
        write_version(routes, "A", *bound)
        for config in ({LEFT_ENV: ""}, {LEFT_ENV: TOKEN}, {RIGHT_ENV: Left.token}, {LEFT_ENV: "invalid\r\nvalue"}):
            rejected = subprocess.run([binary, "0"], env={**env, **config}, capture_output=True, timeout=20)
            assert rejected.returncode and b"Upstream bearer credentials" in rejected.stderr
            assert all(token.encode() not in rejected.stderr for token in (old_left, Right.token, TOKEN))

        def call(port, service):
            request = message("tools/call", service, name=service + "__search", arguments={"query": "闸门"})
            return exchange(port, request, auth)[0]

        with gateway_process(binary, env=env, include_pid=True) as (port, pid):
            assert exchange(port, message("tools/list", "catalog"), auth)[0] == 200
            for name in ("left__search", "right__search", "plain__search"):
                approval(binary, pins_db, name, pins(pins_db, "@registry/" + name, 0)[1])
            assert [call(port, service) for service in ("left", "right", "plain")] == [200, 200, 200]
            write_version(update, "B", {**bound[0], "auth_env": "MCPGUARD_UPSTREAM_TOKEN_ALTERNATE"}, *bound[1:])
            change(port, pid, signal.SIGHUP, "rejected")
            assert call(port, "left") == 200
            Left.token = rotated
            assert call(port, "left") != 200 and Left.rejected == 1
            assert call(port, "right") == 200 and not Right.rejected
        with gateway_process(binary, env={**env, LEFT_ENV: rotated}) as port:
            assert call(port, "left") == call(port, "right") == 200
    contents = trace.read_bytes()
    assert all(value.encode() not in contents for value in (old_left, rotated, Right.token, TOKEN))
    return {"left_authorized": Left.authorized, "right_authorized": Right.authorized,
            "left_rejected_after_rotation": Left.rejected, "right_rejected": Right.rejected,
            "rotation_reused_same_approved_scope": True, "reload_scope_change_rejected": True,
            "credentials_in_trace": False}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcpguard-p5-token-") as tmp:
        print(json.dumps(verify(sys.argv[1], Path(tmp))))
