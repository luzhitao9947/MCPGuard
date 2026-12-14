"""Exercise CIDR-scoped asynchronous DNS and TLS across local address changes."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
from socketserver import BaseRequestHandler, UDPServer
import ssl
import struct
import subprocess
import sys
import tempfile
from threading import Thread
import time

from h2_telemetry_retention import wait
from h5_https import certificate
from m1 import gateway_process
from m4 import env_for
from u3_registry import entry, publish
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler


class DNS(BaseRequestHandler):
    def handle(self):
        request, transport = self.request
        end = 12
        labels = []
        while request[end]:
            size = request[end]
            labels.append(request[end + 1:end + 1 + size].decode("ascii").lower())
            end += size + 1
        kind, _ = struct.unpack_from("!HH", request, end + 1)
        host = ".".join(labels)
        assert host in ("peer.example.invalid", "peer6.example.invalid") and kind in (1, 28)
        addresses = self.server.answers
        self.server.queries.append((host, kind, addresses))
        flags = 0x8180 if addresses else 0x8183
        reply = request[:2] + struct.pack("!HHHHH", flags, 1, len(addresses), 0, 0) + request[12:end + 5]
        for address in addresses:
            wire = socket.inet_pton(socket.AF_INET if kind == 1 else socket.AF_INET6, address)
            reply += b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 1, len(wire)) + wire
        transport.sendto(reply, self.client_address)


class First(DocumentsHandler):
    accepted = 0

    def dispatch(self, request):
        type(self).accepted += 1
        self.reply(request["id"], result={"content": [], "structuredContent": {"peer": self.server.server_address[0]}})


class Second(First):
    accepted = 0


class Forbidden(First):
    accepted = 0


@contextmanager
def serving(server):
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        worker.join(timeout=3)


@contextmanager
def tls_listener(address, port, pair, handler):
    class Listener(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with Listener((address, port), handler) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*pair)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        with serving(server):
            yield server.server_port


def verify(binary, root):
    routes = root / "routes.json"
    authority = certificate(root, "p5-dns-ca")
    pair = certificate(root, "p5-dns-peer", "DNS:peer.example.invalid,DNS:peer6.example.invalid", authority)
    with UDPServer(("127.0.0.1", 0), DNS) as dns, serving(dns):
        dns.answers, dns.queries = ("127.0.0.1",), []
        env = {**env_for("", "off"), "MCPGUARD_ROUTE_CONFIG": str(routes), "MCPGUARD_UPSTREAM_CA": str(authority[0]),
               "MCPGUARD_UPSTREAM_DNS_SERVER": f"127.0.0.1:{dns.server_address[1]}",
               "MCPGUARD_TRACE_LOG": str(root / "dns-audit.jsonl")}

        def call(gateway):
            request = message("tools/call", "dns", name="docs__search", arguments={"query": "check"})
            status, reply = exchange(gateway, request)
            return reply["result"]["structuredContent"]["peer"] if status == 200 else status

        with (tls_listener("127.0.0.1", 0, pair, First) as target,
              tls_listener("127.0.0.2", target, pair, Second),
              tls_listener("127.0.1.1", target, pair, Forbidden)):
            route = entry("docs", target, https=True, tls_name="peer.example.invalid", dns_cidr="127.0.0.0/24")
            publish(routes, route)
            for resolver in ("", "127.0.0.1:0"):
                rejected = subprocess.run([binary, "0"], env={**env, "MCPGUARD_UPSTREAM_DNS_SERVER": resolver},
                                          capture_output=True, timeout=20)
                assert rejected.returncode and b"explicit loopback resolver" in rejected.stderr
            with gateway_process(binary, env=env) as gateway:
                wait(lambda: call(gateway) == "127.0.0.1")
                dns.answers = ("127.0.0.2",)
                wait(lambda: call(gateway) == "127.0.0.2")
                dns.answers = ("127.0.0.2", "127.0.1.1")
                wait(lambda: any(answers == dns.answers for _, _, answers in dns.queries))
                wait(lambda: call(gateway) == 502)
                received = Second.accepted
                for _ in range(4):
                    assert call(gateway) == 502
                    time.sleep(0.02)
                assert Second.accepted == received and Forbidden.accepted == 0
                dns.answers = ()
                wait(lambda: any(not answers for _, _, answers in dns.queries))
                assert call(gateway) == 502
                dns.answers = ("127.0.0.1",)
                wait(lambda: call(gateway) == "127.0.0.1")
        dns.answers = ("::1",)
        with tls_listener("::1", 0, pair, First) as target:
            publish(routes, entry("docs", target, https=True, tls_name="peer6.example.invalid", dns_cidr="::1/128"))
            with gateway_process(binary, env=env) as gateway:
                wait(lambda: call(gateway) == "::1")
    assert any(kind == 28 for _, kind, _ in dns.queries)
    blocked = [attributes for line in (root / "dns-audit.jsonl").read_text(encoding="utf-8").splitlines()
               if (attributes := json.loads(line)["attributes"]).get("mcp.transport.result") == "dns_no_current_address"]
    assert len(blocked) >= 5
    assert all(row["mcp.transport.phase"] == "dns_admission" and not row["mcp.transport.submitted"]
               and row["mcp.upstream.name"] == "docs" for row in blocked)
    return {"dns_queries": dns.queries, "initial_ipv4_and_ipv6": True, "address_rotated": True,
            "mixed_answers_rejected": True, "expired_or_unresolved_failed_closed": True,
            "forbidden_listener_requests": Forbidden.accepted, "tls_verified": True,
            "diagnostic_admission_spans": len(blocked)}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mcpguard-p5-dns-") as tmp:
        print(json.dumps(verify(sys.argv[1], Path(tmp))))
