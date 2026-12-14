"""Probe approved HTTPS tools, handle ownership and certificate lifetimes on loopback."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
import signal
from socketserver import UDPServer
import ssl
import tempfile
from threading import Event, Thread
from time import monotonic_ns, time_ns
from uuid import uuid4

from h5_https import certificate, openssl
from m1 import documents_server, gateway_process
from agents.deterministic import exchange, message
from h2_telemetry_retention import wait
from m4 import env_for
from p5_trusted_dns import DNS, serving
from p5_upstream_bearer import Bearer, LEFT_ENV, RIGHT_ENV
from s2_principals import write
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest
from u3_approval_worker import preload
from u3_multitool import approval
from u3_policy_snapshot import change
from u3_registry import TOKEN, entry, pins
from u3_snapshot import write_version
from u9_telemetry_backoff import metrics


def stamp():
    return {"wall_ns": time_ns(), "mono_ns": monotonic_ns()}


def certificate_record(path):
    details = ssl._ssl._test_decode_cert(str(path))
    stat = path.stat()
    return {"sha256": digest(path), "inode": stat.st_ino, "device": stat.st_dev, "bytes": stat.st_size,
            "not_before_s": ssl.cert_time_to_seconds(details["notBefore"]),
            "not_after_s": ssl.cert_time_to_seconds(details["notAfter"]),
            "san": details.get("subjectAltName", ()), **stamp()}


def dated_leaf(root, authority, original, offset_days):
    directory = root / ("future" if offset_days > 0 else "expired")
    directory.mkdir()
    (directory / "index").touch()
    (directory / "serial").write_text("01\n", encoding="ascii")
    config = directory / "ca.conf"
    config.write_text(f"""[ca]
default_ca=local
[local]
database={directory}/index
serial={directory}/serial
new_certs_dir={directory}
default_md=sha256
policy=subject
[subject]
commonName=supplied
[leaf]
basicConstraints=CA:FALSE
extendedKeyUsage=serverAuth
subjectAltName=IP:127.0.0.1
""", encoding="ascii")
    start = datetime.now(timezone.utc) + timedelta(days=offset_days)
    end = start + timedelta(days=1)
    signed = directory / "leaf.pem"
    openssl("ca", "-batch", "-notext", "-config", config, "-extensions", "leaf", "-cert", authority[0],
            "-keyfile", authority[1], "-in", original[0].with_suffix(".csr"), "-out", signed,
            "-startdate", start.strftime("%y%m%d%H%M%SZ"), "-enddate", end.strftime("%y%m%d%H%M%SZ"))
    return signed, original[1]


@contextmanager
def peer(pair, token, label, observations, keep_alive=False, release=None):
    class Bound(Bearer):
        protocol_version = "HTTP/1.1" if keep_alive else "HTTP/1.0"
        authorized = rejected = 0
        previous = None
        waiting = Event()

        def read_mcp_request(self):
            bearer = self.headers.get_all("Authorization")
            valid = bearer == ["Bearer " + self.token]
            stale = bool(self.previous and bearer == ["Bearer " + self.previous])
            result = super().read_mcp_request()
            observations.append({"event": "request", "peer": label, "port": self.server.server_port,
                                 "client_port": self.client_address[1], "authorized": valid,
                                 "known_stale": stale, "method": result["method"] if result else None,
                                 "id": result["id"] if result else None, **stamp()})
            if release and result and result["id"] == "overlap-" + label and result["method"] == "tools/list":
                self.waiting.set()
                if not release.wait(4):
                    self.send_error(503)
                    return None
            return result

    class LocalServer(ThreadingHTTPServer):
        def get_request(self):
            stream, address = super().get_request()
            stream.settimeout(5)
            sample = {"peer": label, "port": self.server_port, "client_port": address[1], **stamp()}
            try:
                channel = context.wrap_socket(stream, server_side=True)
            except ssl.SSLError as error:
                observations.append({**sample, "event": "handshake_error", "reason": error.reason})
                stream.close()
                raise
            observations.append({**sample, "event": "handshake", "version": channel.version(),
                                 "session_reused": channel.session_reused})
            return channel, address

    Bound.token = token
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*pair)
    context.set_alpn_protocols(["http/1.1"])
    with LocalServer(("127.0.0.1", 0), Bound) as server:
        ready = Event()

        def serve():
            ready.set()
            server.serve_forever(poll_interval=.025)

        thread = Thread(target=serve)
        thread.start()
        try:
            assert ready.wait(2)
            observations.append({"event": "listening", "peer": label, "port": server.server_port, **stamp()})
            yield server.server_port, Bound
        finally:
            server.shutdown()
            thread.join(3)
            assert not thread.is_alive()
            observations.append({"event": "stopped", "peer": label, "port": server.server_port, **stamp()})


def handle_check(path):
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    handles = defaultdict(list)
    for row in records:
        handles[row["handle"]].append(row["event"])
    assert handles and all(row["valid"] == 1 for row in records)
    assert all(sequence == ["init", "add", "remove", "cleanup"] for sequence in handles.values())
    return records


def safe_diagnostics(log, audit, credentials):
    raw = log.read_bytes() + audit.read_bytes()
    if any(secret.encode() in raw for secret in credentials):
        raise AssertionError("Credential present in local test diagnostics")
    if b"ERROR: AddressSanitizer" in raw or b"runtime error:" in raw:
        raise AssertionError("Sanitizer diagnostic in local test")
    transfers = []
    for row in read_rows([audit]):
        if row["event"] != "mcp.upstream.request":
            continue
        fields = row["attributes"]
        transfers.append({"trace": row["trace_id"], "start_ns": int(row["start_unix_ns"]),
                          "duration_us": row["duration_us"], "method": fields["mcp.method"],
                          "server": fields["mcp.upstream.name"], "result": fields["mcp.transport.result"],
                          "curl_code": fields.get("mcp.transport.curl_code"),
                          "http": fields.get("http.response.status_code")})
    return transfers


def scoped_env(binary, root, scope, authorities, observer):
    env = {**env_for("", "off"), "MCPGUARD_SECURITY": "full", "MCPGUARD_TOKEN": TOKEN,
           "MCPGUARD_ROUTE_CONFIG": str(root / "routes.json"), "MCPGUARD_UPSTREAM_CA": str(authorities),
           "MCPGUARD_TRACE_LOG": str(root / (scope + ".jsonl")), "MCPGUARD_POLICY": str(root / "policy.json"),
           "MCPGUARD_BASELINES": str(root / "pins.sqlite"), "MCPGUARD_METRICS": "on"}
    if observer:
        env.update(LD_PRELOAD=preload(str(binary), str(observer)),
                   MCPGUARD_TEST_EASY_OBSERVATIONS=str(root / (scope + ".handles")))
    return env


def scenario(binary, root, observer, profile):
    observed, requests, transfers, handles = [], [], [], []
    release = Event()
    authority = certificate(root, "test-ca")
    name = "peer.example.invalid"
    san = "DNS:" + name if profile in ("pinned", "dns") else "IP:127.0.0.1"
    leaf = certificate(root, "test-peer", san, authority)
    certs = {"issuer": certificate_record(authority[0]), "leaf": certificate_record(leaf[0])}
    snapshot = root / "ca-snapshot.pem"
    shutil.copyfile(authority[0], snapshot)
    certs["configured"] = certificate_record(snapshot)
    assert certs["configured"]["sha256"] == certs["issuer"]["sha256"]
    write(root / "policy.json", {"rules": []})
    left_key, right_key, rotated = (secrets.token_urlsafe(32) for _ in range(3))
    credentials = (TOKEN, left_key, right_key, rotated)
    assert len(set(credentials)) == 4
    auth = {"Authorization": "Bearer " + TOKEN}
    keep = profile == "reuse"
    with ExitStack() as stack:
        left, handler = stack.enter_context(peer(leaf, left_key, "left", observed, keep, release))
        right, other = stack.enter_context(peer(leaf, right_key, "right", observed, keep, release))
        plain = stack.enter_context(documents_server())
        bindings = {}
        resolver = None
        if profile == "dns":
            resolver = stack.enter_context(UDPServer(("127.0.0.1", 0), DNS))
            resolver.queries, resolver.answers = [], ("127.0.0.1",)
            stack.enter_context(serving(resolver))
            bindings = {"tls_name": name, "dns_cidr": "127.0.0.0/24"}
        elif profile == "pinned":
            bindings = {"tls_name": name, "address": "127.0.0.1"}
        tool = {"name": "search", "effect": "READ_ONLY"} if keep else "search"
        routes = [entry("left", left, tool, https=True, auth_env=LEFT_ENV, **bindings),
                  entry("right", right, tool, https=True, auth_env=RIGHT_ENV, **bindings), entry("plain", plain)]
        write_version(root / "routes.json", "A", *routes)
        write_version(root / "candidate.json", "B", {**routes[0], "auth_env": "MCPGUARD_UPSTREAM_TOKEN_ALT"}, *routes[1:])

        def invoke(gateway, service, case):
            identity = case + "-" + service
            trace = uuid4().hex
            sent = stamp()
            status, response = exchange(gateway, message("tools/call", identity, name=service + "__search",
                arguments={"query": "闸门"}), {**auth, "traceparent": f"00-{trace}-1234567890abcdef-01"})
            items = response.get("result", {}).get("structuredContent", {}).get("hits", [])
            requests.append({"id": identity, "trace": trace, "http": status, "server": service,
                             "semantic_ok": (response.get("id") == identity and bool(items) and items[0]["id"] == "DOC-001"),
                             "expected_rejection": case == "stale", **sent})

        def resources(gateway, event):
            current = metrics(gateway)
            sample = {"event": event, "upstream": current["mcpguard_upstream_requests"],
                      "contexts": current["mcpguard_proxy_request_contexts"], **stamp()}
            observed.append(sample)
            return sample["upstream"], sample["contexts"]

        for index, active in enumerate((left_key, rotated)):
            scope = f"gateway-{index}"
            env = {**scoped_env(binary, root, scope, snapshot, observer), LEFT_ENV: active, RIGHT_ENV: right_key,
                   "MCPGUARD_ROUTE_RELOAD": str(root / "candidate.json"), "MCPGUARD_ROUTE_STATE": str(root / "state.sqlite")}
            if resolver:
                env["MCPGUARD_UPSTREAM_DNS_SERVER"] = f"127.0.0.1:{resolver.server_address[1]}"
                before = len(resolver.queries)
            errors = root / (scope + ".log")
            with errors.open("xb") as log, gateway_process(str(binary), env=env, stderr=log, include_pid=True) as (gateway, pid):
                observed.append({"event": "gateway-ready", "phase": index, **stamp()})
                if resolver:
                    wait(lambda: len(resolver.queries) >= before + 2)
                if index == 0:
                    status, initial = exchange(gateway, message("tools/list", "enroll"), auth)
                    assert status == 200 and initial["result"]["tools"] == []
                    for item in routes:
                        registered = item["id"] + "__search"
                        pending = pins(root / "pins.sqlite", "@registry/" + registered, 0)
                        if not pending or not pending[1]:
                            raise AssertionError("An initial TLS or approval probe failed")
                        approval(str(binary), root / "pins.sqlite", registered, pending[1])
                    if profile == "snapshot":
                        foreign = certificate(root, "other-ca")
                        foreign[0].replace(snapshot)
                        certs["replaced"] = certificate_record(snapshot)
                        assert certs["replaced"]["sha256"] != certs["issuer"]["sha256"]
                        leaf[0].unlink()
                        leaf[1].unlink()
                        observed.append({"event": "ca-replaced-leaf-files-removed", **stamp()})
                    for service in ("left", "right", "plain"):
                        invoke(gateway, service, "serial")
                    with ThreadPoolExecutor(2) as executor:
                        futures = [executor.submit(invoke, gateway, item, "overlap") for item in ("left", "right")]
                        try:
                            if handler.waiting.wait(1) and other.waiting.wait(1):
                                resources(gateway, "overlap")
                        finally:
                            release.set()
                        for future in futures:
                            future.result(timeout=6)
                    change(gateway, pid, signal.SIGHUP, "rejected")
                    invoke(gateway, "left", "after-rejected-reload")
                    handler.previous, handler.token = left_key, rotated
                    invoke(gateway, "left", "stale")
                    invoke(gateway, "right", "unaffected")
                else:
                    for service in ("right", "left"):
                        invoke(gateway, service, "restarted")
                assert resources(gateway, "drained") == (0, 0)
            observed.append({"event": "gateway-stopped", "phase": index, **stamp()})
            transfers.extend(safe_diagnostics(errors, root / (scope + ".jsonl"), credentials))
            if observer:
                handles.extend({**row, "phase": index} for row in handle_check(root / (scope + ".handles")))
            if index == 0 and profile == "snapshot":
                shutil.copyfile(authority[0], snapshot)
                assert digest(snapshot) == certs["issuer"]["sha256"]
        dns_queries = resolver.queries if resolver else []

    calls = [row for row in observed if row["event"] == "request"]
    invalid = [row for row in calls if not row["authorized"]]
    successful = [row for row in requests if not row["expected_rejection"]]
    unexpected = [row["id"] for row in successful if row["http"] != 200 or not row["semantic_ok"]]
    tls = [item for item in transfers if item["server"] != "plain"]
    handshakes = [event for event in observed if event["event"] == "handshake"]
    reuse = len(calls) - len(handshakes)
    verification_failures = sum(item["result"] == "tls_verification_failed" for item in tls)
    completion = [row for row in handles if row["event"] == "remove"]
    if not unexpected and not verification_failures:
        assert len(invalid) == 1 and invalid[0]["known_stale"] and invalid[0]["peer"] == "left"
        assert next(row for row in requests if row["expected_rejection"])["http"] == 502
        assert len(tls) == len(calls) == 19
        assert sum(item["http"] == 401 for item in tls) == 1
        assert [(item["upstream"], item["contexts"]) for item in observed if item["event"] == "overlap"] == [(2, 2)]
        assert reuse > 0 if keep else reuse == 0
        assert all([row["method"] for row in calls if row["id"] == rpc["id"] and row["peer"] == rpc["server"]]
                   == ["tools/list", "tools/call"] for rpc in successful if rpc["server"] != "plain")
        assert all(certs[c]["not_before_s"] <= row["wall_ns"] // 10**9 < certs[c]["not_after_s"]
                   for c in ("issuer", "leaf") for row in handshakes)
        if observer:
            assert len(completion) == len(transfers)
            ports = [row for row in completion if row["peer_port"] in (left, right)]
            assert Counter((r["peer_port"], r["local_port"]) for r in ports) == Counter(
                (r["port"], r["client_port"]) for r in calls)
            assert all(row["tls_verify_result"] == 0 for row in ports)
            assert sum(row["new_connections"] == 0 for row in ports) == reuse
    return {"profile": profile, "observer": bool(observer), "certificates": certs, "gateway_transfers": transfers,
            "endpoint_observations": observed, "client": requests, "handles": handles, "dns": dns_queries,
            "summary": {"tls_transfers": len(tls), "verification_failures": verification_failures,
                        "unanticipated_failures": unexpected, "expected_stale_rejections": sum(r["known_stale"] for r in invalid),
                        "handshakes": len(handshakes), "reuse_count": reuse, "ordinary_requests": len(successful),
                        "observed_handles": len(completion)}}


def rejected_chain(binary, root, observer, condition):
    authority = certificate(root, "control-ca")
    leaf = certificate(root, "control-leaf", "IP:127.0.0.1", authority)
    chain = authority[0]
    if condition in ("expired", "future"):
        leaf = dated_leaf(root, authority, leaf, -2 if condition == "expired" else 1)
    if condition == "wrong-ca":
        chain = certificate(root, "foreign-ca")[0]
    observations = []
    credential = secrets.token_urlsafe(32)
    write(root / "policy.json", {"rules": []})
    parameters = {"address": "127.0.0.1", "tls_name": "other.invalid"} if condition == "wrong-name" else {}
    with peer(leaf, credential, "left", observations) as (port, _):
        write_version(root / "routes.json", "strict", entry("left", port, https=True, auth_env=LEFT_ENV, **parameters))
        env = {**scoped_env(binary, root, "negative", chain, observer), LEFT_ENV: credential}
        errors = root / "negative.log"
        with errors.open("xb") as log, gateway_process(str(binary), env=env, stderr=log) as gateway:
            status, reply = exchange(gateway, message("tools/list", "control"), {"Authorization": "Bearer " + TOKEN})
            assert status == 502 and "error" in reply
    transfers = safe_diagnostics(errors, root / "negative.jsonl", (credential, TOKEN))
    assert len(transfers) == 1 and transfers[0]["result"] == "tls_verification_failed" and transfers[0]["curl_code"] == 60
    assert not any(event["event"] == "request" for event in observations)
    return {"condition": condition, "http": status, "configured": certificate_record(chain),
            "issuer": certificate_record(authority[0]),
            "leaf": certificate_record(leaf[0]), "gateway_transfers": transfers, "endpoint_observations": observations,
            "handles": handle_check(root / "negative.handles") if observer else []}


def verify(binary, output, observer, rounds):
    output.mkdir()
    samples = []
    plan = [(False, "fresh") for _ in range(rounds)]
    if observer:
        plan.extend((True, "fresh") for _ in range(rounds))
    plan.extend((bool(observer), profile) for profile in ("snapshot", "pinned", "dns", "reuse"))
    write(output / "plan.json", {"gateway_sha256": digest(binary), "observer_sha256": digest(observer) if observer else None,
          "arms": plan, "negative_controls": ["wrong-ca", "wrong-name", "expired", "future"]})
    for seq, (instrument, profile) in enumerate(plan):
        with tempfile.TemporaryDirectory(prefix="r1-lifecycle-") as temp:
            sample = scenario(binary, Path(temp), observer if instrument else None, profile)
        assert not Path(temp).exists()
        sample["endpoint_observations"].append({"event": "tmp-removed", **stamp()})
        summary = sample["summary"]
        samples.append(summary)
        write(output / f"run-{seq:02d}.json", sample)
        print(json.dumps({"index": seq, "profile": profile, **summary}), flush=True)
    for condition in ("wrong-ca", "wrong-name", "expired", "future"):
        with tempfile.TemporaryDirectory(prefix="r1-control-") as temp:
            record = rejected_chain(binary, Path(temp), observer, condition)
            write(output / (condition + ".json"), record)
    totals = Counter()
    for row in samples:
        totals.update({key: value for key, value in row.items() if type(value) is int})
    totals["unanticipated_failures"] = sum(len(item["unanticipated_failures"]) for item in samples)
    report = {"original_root_cause": "UNKNOWN_ROOT_CAUSE", "windows": len(samples), "negative_controls": 4,
              **totals, "verification_failure_rate": totals["verification_failures"] / totals["tls_transfers"]}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "runner_sha256": digest(Path(__file__)),
          "observer_sha256": digest(observer) if observer else None,
          "sha256": {p.name: digest(p) for p in output.iterdir()}})
    print(json.dumps(report))
    if report["unanticipated_failures"] or report["verification_failures"]:
        raise AssertionError("Unexpected failure in a valid lifecycle window")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--observer", type=Path)
    cli.add_argument("--rounds", type=int, choices=range(1, 9), default=3)
    args = cli.parse_args()
    verify(args.gateway.resolve(strict=True), args.output.resolve(),
           args.observer.resolve(strict=True) if args.observer else None, args.rounds)
