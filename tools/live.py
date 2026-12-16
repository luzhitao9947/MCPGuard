"""Serve the two registered loopback observations, independently of the browser."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import ctypes
import fcntl
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
from threading import Thread

from agents.deterministic import VERSION, exchange, message
from servers.network_diagnostics import DiagnosticHandler, DiagnosticServer, TOOLS

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home() / ".local/state/mcpguard-live"
ROLES = {"metrics": "metrics", "diagnostics": "active"}


def definition(role, revision):
    if role == "metrics":
        text = ("Read the current MCPGuard gateway runtime metrics for the only registered node 'gateway'. "
                "Returns active, queued and upstream requests, peak reactor timer lag in microseconds and sample time.")
    else:
        text = ("Check TCP reachability of the registered service on node 'gateway' by opening a real loopback "
                "connection to its configured gateway port. Returns tcp_status, elapsed_us and observation time. "
                "Reachability alone does not establish application health.")
        if revision == 2:
            text += " Node identifiers are limited to 16 characters."
    limit = 16 if role == "active" and revision == 2 else 48
    return {"name": TOOLS[role], "description": text, "inputSchema": {"type": "object",
            "properties": {"node": {"type": "string", "enum": ["gateway"], "maxLength": limit}},
            "required": ["node"], "additionalProperties": False}}


def digest_for_display(binding, spec):
    """Mirror only the JSON subset used by these two tools. Never used for approval."""
    def string(s):
        raw = s.encode()
        return str(len(raw)).encode() + b":" + raw

    def typed(item):
        if type(item) is str:
            return b"6" + string(item)
        if type(item) is dict:
            return b"4" + b"".join(string(k) + typed(item[k]) for k in sorted(item)) + b"}"
        if type(item) is list:
            return b"5" + b"".join(map(typed, item)) + b"]"
        if type(item) in (bool, int):
            return (b"1" if type(item) is bool else b"3") + string(json.dumps(item))
        raise ValueError("Unsupported diagnostic schema")

    route = "{id}:{port}:{protocol}:https:auth={auth_env}".format_map(binding)
    return sha256(b"MCPGuard bound upstream fingerprint v1\0" + string(route) + typed(spec)).hexdigest()


def snapshots(run, pins, upstreams, served):
    approved = {}
    if pins.is_file():
        with closing(sqlite3.connect(pins.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            approved = dict(db.execute("SELECT tool,approved FROM tool_pins_v1 WHERE port=0"))
    result = {}
    for route, spec in zip(upstreams, served, strict=True):
        key = route["id"] + "__" + route["tool"]
        old = approved.get("@registry/" + key)
        # Only attach a previous definition if our fixed revision matches its actual approved digest.
        baseline = None
        for revision in (1, 2):
            candidate = definition(ROLES[route["id"]], revision)
            if digest_for_display(route, candidate) == old:
                baseline = {"definition": candidate, "digest": old}
                break
        result[key] = {"baseline": baseline, "current": spec, "current_digest": digest_for_display(route, spec)}
    # The existing read-only endpoint accepts three bounded objects. No historical tasks are loaded.
    write_json(run / "workflow.json", {})
    write_json(run / "trace.json", {})
    write_json(run / "experiments.json", {"live_definitions": result})


class ProtectedDiagnostic(DiagnosticHandler):
    def read_mcp_request(self):
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not secrets.compare_digest(auth[0].encode(), self.server.bearer):
            self.send_error(401)
            return None
        del self.headers["Authorization"]
        return super().read_mcp_request()

    def reply(self, request_id, *, result=None, error=None, status=200):
        if getattr(self, "_trace", None):
            self._trace.attributes["mcp.server.name"] = self.server.name
        if result and "tools" in result:
            result["tools"] = [self.server.definition]
        if result and "structuredContent" in result:
            data = result["structuredContent"]
            result["content"] = [{"type": "text", "text": json.dumps(data)}]
            if self._trace:
                self._trace.attributes["observation"] = data
        super().reply(request_id, result=result, error=error, status=status)


class LiveTool(DiagnosticServer):
    def process_request_thread(self, request, address):
        request.settimeout(4)
        super().process_request_thread(request, address)


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def credential(path):
    if not path.exists():
        with path.open("x", encoding="ascii") as stream:
            stream.write(secrets.token_hex(32) + "\n")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 65:
        raise PermissionError(f"Expected a private regular credential file at {path}")
    value = path.read_text("ascii").strip()
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError(f"Invalid credential file at {path}")
    return value


def certificates(folder):
    cert, key = folder / "upstream.pem", folder / "upstream.key"
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "365",
                        "-subj", "/CN=mcpguard-loopback", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, timeout=15, stderr=subprocess.PIPE)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
    finally:
        key.unlink(missing_ok=True)
    return cert, ctx


def exec_gateway(parent, binary, port):
    """Run in a fresh, single-threaded process, never in a threaded preexec_fn."""
    # Linux/WSL2 preserves this signal across exec of our unprivileged C binary.
    pr_set_pdeathsig = 1
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    if prctl(pr_set_pdeathsig, ctypes.c_ulong(signal.SIGTERM), ctypes.c_ulong(0),
             ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    # The launcher may have exited before the kernel registered the signal.
    if os.getppid() != parent:
        raise SystemExit("Live launcher exited before gateway startup")
    os.execv(binary, [binary, port])


def check_ports(ports):
    # Only a diagnostic. The actual listeners still have to bind successfully.
    for role, port in zip(("data", "admin", "metrics", "diagnostics"), ports, strict=True):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Unable to bind loopback listener ({role}) 127.0.0.1:{port}: "
                                   f"{exc}. Check in WSL: ss -ltnp 'sport = :{port}'") from None


@contextmanager
def gateway(binary, port, env):
    command = [sys.executable, "-B", "-m", "tools.live", "--exec-gateway", str(os.getpid()), str(binary), str(port)]
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, text=True, env=env) as proc:
        try:
            if not select.select([proc.stdout], [], [], 30)[0] or proc.stdout.readline().strip() != (
                    f"MCPGuard listening on 127.0.0.1:{port}"):
                raise RuntimeError("Gateway startup failed. Check data/admin ports, route files and gateway stderr.")
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise RuntimeError("Gateway did not exit on SIGTERM")


def state(admin, reader):
    with closing(HTTPConnection("127.0.0.1", admin, timeout=4)) as conn:
        conn.request("GET", "/state", headers={"Authorization": "Bearer " + reader})
        reply = conn.getresponse()
        if reply.status != 200:
            raise RuntimeError("Admin listener readiness check failed")
        return json.loads(reply.read())


def enroll(binary, pins, port, token):
    status, result = exchange(port, message("tools/list", "live-initial-enrollment"), {"Authorization": "Bearer " + token})
    if status != 200 or "result" not in result:
        raise RuntimeError("Initial discovery failed")
    with closing(sqlite3.connect(pins.as_uri() + "?mode=ro", uri=True)) as db:
        observed = dict(db.execute("SELECT tool, pending FROM tool_pins_v1 WHERE approved IS NULL"))
    if set(observed) != {"@registry/metrics__sample", "@registry/diagnostics__probe"} or not all(observed.values()):
        raise RuntimeError("Initial discovery did not yield both fresh pending tools")
    for tool, digest in observed.items():
        subprocess.run([binary, "--approve-route", pins, tool.removeprefix("@registry/"), digest], check=True, timeout=10)


def serve(args):
    os.umask(0o077)
    folder = args.state_dir.expanduser().absolute()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = folder.lstat()
    if os.getuid() == 0 or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Run as an ordinary user with a private state directory (0700)")
    binary = args.gateway.resolve(strict=True)
    ports = [args.port, args.admin_port, args.metrics_port, args.probe_port]
    if len(set(ports)) != 4 or not all(1 <= p <= 65535 for p in ports):
        raise ValueError("Four distinct loopback ports are required")
    with ExitStack() as stack:
        lock = stack.enter_context((folder / "owner.lock").open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Live state directory already in use. Use the running instance or stop "
                               "its launcher with Ctrl+C before starting another one.") from None
        check_ports(ports)
        current = folder / "current.json"
        current.unlink(missing_ok=True)
        pins = folder / "pins.sqlite"
        if args.enroll and (pins.exists() or args.revision != 1):
            raise ValueError("--enroll only permits first setup of revision 1; use the admin approval UI for changes")
        token, admin, reader = (credential(folder / (name + ".token")) for name in ("data", "admin", "reader"))
        run = Path(tempfile.mkdtemp(dir=folder, prefix="run-"))
        cert, tls = certificates(run)
        os.environ["MCPGUARD_PY_TRACE_LOG"] = str(run / "upstream.jsonl")
        env = {k: v for k, v in os.environ.items() if not k.startswith("MCPGUARD_")}
        routes = run / "routes.json"
        policy = run / "policy.json"
        write_json(policy, {"rules": []})
        env.update(MCPGUARD_SECURITY="full", MCPGUARD_FIRST_TRUST="explicit", MCPGUARD_TOKEN=token,
                   MCPGUARD_PIN_HISTORY="on",
                   MCPGUARD_POLICY=str(policy), MCPGUARD_BASELINES=str(pins), MCPGUARD_ROUTE_CONFIG=str(routes),
                   MCPGUARD_ROUTE_RELOAD=str(routes), MCPGUARD_ROUTE_STATE=str(folder / "routes.sqlite"),
                   MCPGUARD_UPSTREAM_CA=str(cert), MCPGUARD_ADMIN_TOKEN=admin, MCPGUARD_ADMIN_READ_TOKEN=reader,
                   MCPGUARD_ADMIN_PORT=str(args.admin_port), MCPGUARD_ADMIN_WEB_ROOT=str(args.assets.resolve(strict=True)),
                   MCPGUARD_TRACE_LOG=str(run / "gateway.jsonl"), MCPGUARD_METRICS="on", MCPGUARD_LIVE_CALLS="on",
                   MCPGUARD_LEGACY="on" if args.legacy else "off", MCPGUARD_INSTANCE_ID="live-"+secrets.token_hex(6))
        upstreams, served = [], []
        for (name, role), port in zip(ROLES.items(), ports[2:]):
            setting = "MCPGUARD_UPSTREAM_TOKEN_" + name.upper()
            env[setting] = secrets.token_hex(32)
            server = stack.enter_context(LiveTool(port, role, "gateway", target=args.port,
                                                  token=token if role == "metrics" else None))
            server.RequestHandlerClass = ProtectedDiagnostic
            server.name = name
            server.bearer = ("Bearer " + env[setting]).encode()
            server.definition = definition(role, args.revision)
            served.append(server.definition)
            server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
            thread = Thread(target=server.serve_forever, args=(.1,))
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            upstreams.append({"id": name, "port": port, "protocol": VERSION, "tool": TOOLS[role],
                              "https": True, "auth_env": setting})
        write_json(routes, {"schema_version": 2, "config_version": "live", "upstreams": upstreams})
        snapshots(run, pins, upstreams, served)
        env["MCPGUARD_ADMIN_EVIDENCE"] = str(run)
        proc = stack.enter_context(gateway(binary, args.port, env))
        view = state(args.admin_port, reader)
        if view.get("instance_id") != env["MCPGUARD_INSTANCE_ID"]:
            raise RuntimeError("Gateway instance mismatch")
        if {u["id"]: u["port"] for u in view["upstreams"]} != {u["id"]: u["port"] for u in upstreams}:
            raise RuntimeError("Persisted routes use different upstream ports; restore them or use a fresh state directory")
        if args.enroll:
            enroll(binary, pins, args.port, token)
        meta = {"pid": os.getpid(), "gateway_pid": proc.pid, "epoch": view["control_epoch"],
                "instance": view["instance_id"], "directory": str(run), "revision": args.revision,
                "data_url": f"http://127.0.0.1:{args.port}/mcp" + ("/legacy" if args.legacy else ""),
                "console_url": f"http://127.0.0.1:{args.admin_port}/", "enrollment": args.enroll}
        write_json(run / "session.json", meta)
        write_json(current, meta)
        stack.callback(current.unlink, missing_ok=True)
        print(json.dumps(meta), flush=True)
        print(f"Credentials stay in {folder} (data.token / admin.token / reader.token). Ctrl+C to stop.", flush=True)
        code = proc.wait()
        raise RuntimeError(f"Gateway exited unexpectedly (exit {code})")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--exec-gateway"] and len(sys.argv) == 5:
        exec_gateway(int(sys.argv[2]), sys.argv[3], sys.argv[4])

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gateway", type=Path, required=True)
    cli.add_argument("--assets", type=Path, default=ROOT / "web-admin/dist")
    cli.add_argument("--state-dir", type=Path, default=HOME)
    cli.add_argument("--enroll", action="store_true", help="first setup only: discover and approve the two revision 1 tools")
    cli.add_argument("--legacy", action="store_true", help="also enable /mcp/legacy and advertise that URL")
    cli.add_argument("--revision", type=int, choices=(1, 2), default=1,
                     help="diagnostics__probe definition for this run, default 1")
    for name, port in (("port", 18787), ("admin-port", 18788), ("metrics-port", 18789), ("probe-port", 18790)):
        cli.add_argument("--" + name, type=int, default=port)

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        serve(cli.parse_args())
    except KeyboardInterrupt:
        pass
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(f"Live service failed: {exc}")
