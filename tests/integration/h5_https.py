"""Verify loopback TLS trust, IP SAN validation, and fixed routing with real HTTPS."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from threading import Thread

from m1 import documents_server, gateway_process
from m4 import env_for
from u3_registry import entry, publish
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler


class Fixture(DocumentsHandler):
    requests = 0
    redirect = None

    def dispatch(self, request):
        type(self).requests += 1
        if self.redirect:
            self.send_response(302)
            self.send_header("Location", self.redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().dispatch(request)


class UnreachableTarget(Fixture):
    requests = 0


def openssl(*args):
    subprocess.run(["openssl", *map(str, args)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)


def certificate(root, name, san=None, authority=None):
    key, request, signed = (root / f"{name}.{kind}" for kind in ("key", "csr", "pem"))
    if authority is None:
        openssl("req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", 2, "-subj", f"/CN={name}",
                "-keyout", key, "-out", signed)
    else:
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}", "-keyout", key, "-out", request)
        extensions = root / f"{name}.ext"
        extensions.write_text(f"basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName={san}\n", encoding="ascii")
        openssl("x509", "-req", "-in", request, "-CA", authority[0], "-CAkey", authority[1], "-CAcreateserial",
                "-days", 2, "-extfile", extensions, "-out", signed)
    return signed, key


@contextmanager
def tls_fixture(pair, address="127.0.0.1", handler=Fixture):
    class Listener(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET

    with Listener((address, 0), handler) as listener:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*pair)
        listener.socket = context.wrap_socket(listener.socket, server_side=True)
        thread = Thread(target=listener.serve_forever)
        thread.start()
        try:
            yield listener.server_port
        finally:
            listener.shutdown()
            thread.join()


def verify(binary, root):
    ca = certificate(root, "trusted")
    other = certificate(root, "untrusted")
    good = certificate(root, "fixture", "IP:127.0.0.1", ca)
    pinned = certificate(root, "pinned", "DNS:fixture.invalid", ca)
    wrong = certificate(root, "wrong", "DNS:localhost", ca)
    routes = root / "routes.json"
    snapshot = root / "snapshot.pem"
    shutil.copyfile(ca[0], snapshot)
    common = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes)}

    def call(port):
        return exchange(port, message("tools/call", "tls", name="docs__search", arguments={"query": "闸门"}))

    with tls_fixture(good) as upstream, documents_server(UnreachableTarget) as destination:
        publish(routes, entry("docs", upstream, "search", https=True))
        rejected = subprocess.run([binary, "0"], env=common, capture_output=True, timeout=5)
        assert rejected.returncode != 0 and b"require MCPGUARD_UPSTREAM_CA" in rejected.stderr
        with gateway_process(binary, env={**common, "MCPGUARD_UPSTREAM_CA": str(snapshot)}) as gateway:
            shutil.copyfile(other[0], snapshot)
            status, result = call(gateway)
            assert status == 200 and result["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"
            Fixture.redirect = f"http://127.0.0.1:{destination}/mcp"
            try:
                assert call(gateway)[0] == 502
                assert UnreachableTarget.requests == 0
            finally:
                Fixture.redirect = None
        cert_failure(binary, root / "untrusted.jsonl", common, other[0])

    with tls_fixture(wrong) as upstream:
        publish(routes, entry("docs", upstream, "search", https=True))
        cert_failure(binary, root / "name.jsonl", common, ca[0])

    trusted = {**common, "MCPGUARD_UPSTREAM_CA": str(ca[0])}
    for address in ("127.0.0.1", "::1"):
        with tls_fixture(pinned, address) as upstream:
            publish(routes, entry("docs", upstream, "search", https=True, address=address, tls_name="fixture.invalid"))
            with gateway_process(binary, env=trusted) as gateway:
                assert call(gateway)[0] == 200
    for invalid in ({"address": "169.254.169.254"}, {"address": "::ffff:127.0.0.1"},
                    {"address": "127.0.0.1", "tls_name": "0x7f000001"}, {"address": "localhost"},
                    {"tls_name": "fixture.invalid"}):
        publish(routes, entry("docs", 55555, "search", https=True, **invalid))
        startup = subprocess.run([binary, "0"], env=trusted, capture_output=True, timeout=5)
        assert startup.returncode != 0 and b"configuration is unreadable or invalid" in startup.stderr, invalid


def cert_failure(binary, trace, common, ca):
    before = Fixture.requests
    with gateway_process(binary, env={**common, "MCPGUARD_UPSTREAM_CA": str(ca), "MCPGUARD_TRACE_LOG": str(trace)}) as gateway:
        status, reply = exchange(gateway, message("tools/list", "negative"))
        assert status == 502 and "error" in reply
        assert Fixture.requests == before
    assert any(json.loads(line)["attributes"].get("mcp.transport.result") == "tls_verification_failed"
               for line in trace.read_text(encoding="utf-8").splitlines())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        verify(sys.argv[1], Path(temporary))
    print("Trusted IP SAN, frozen CA, no redirects, unknown CA and wrong IP SAN verified")
