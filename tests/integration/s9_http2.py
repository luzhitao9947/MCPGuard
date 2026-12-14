"""Observe actual ALPN and modern MCP on a local HTTP/2-only TLS upstream."""
import argparse
from contextlib import ExitStack
from importlib.metadata import version
import json
from pathlib import Path
import shutil
import socketserver
import ssl
import tempfile

from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, RequestReceived, StreamEnded

from m1 import gateway_process
from agents.deterministic import exchange, message
from h5_https import Fixture, certificate, tls_fixture
from m4 import env_for
from p5_trusted_dns import serving
from s2_principals import write
from tools.trace_report import read_rows
from tools.v2_stream_experiment import digest, tree_hash
from u3_registry import TOKEN, entry, publish


class Peer(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        assert self.request.selected_alpn_protocol() == "h2"
        h2 = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
        h2.initiate_connection()
        self.request.sendall(h2.data_to_send())
        requests = {}
        while data := self.request.recv(16384):
            for event in h2.receive_data(data):
                if isinstance(event, RequestReceived):
                    headers = dict(event.headers)
                    assert headers[":method"] == "POST" and headers[":path"] == "/mcp"
                    requests[event.stream_id] = bytearray()
                if isinstance(event, DataReceived):
                    body = requests[event.stream_id]
                    body.extend(event.data)
                    assert len(body) <= 65536
                    h2.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                if isinstance(event, StreamEnded):
                    rpc = json.loads(requests.pop(event.stream_id))
                    method = rpc["method"]
                    self.server.observations.append({"alpn": "h2", "stream": event.stream_id, "method": method})
                    result = {"resultType": "complete"}
                    if method == "tools/list":
                        result.update(tools=[{"name": "search", "inputSchema": {"type": "object"}}], ttlMs=0, cacheScope="private")
                    else:
                        assert method == "tools/call" and rpc["params"]["name"] == "search"
                        result.update(content=[], structuredContent={"transport": "h2"})
                    encoded = json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result}).encode()
                    h2.send_headers(event.stream_id, [(":status", "200"), ("content-type", "application/json"),
                                                       ("content-length", str(len(encoded)))])
                    h2.send_data(event.stream_id, encoded, end_stream=True)
            self.request.sendall(h2.data_to_send())


class HttpOne(Fixture):
    protocol_version = "HTTP/1.1"


def verify(binary, output, root):
    ca = certificate(root, "http2-ca")
    leaf = certificate(root, "http2-peer", "IP:127.0.0.1", ca)
    shutil.copyfile(ca[0], output / "fixture-ca.pem")
    shutil.copyfile(leaf[0], output / "fixture-leaf.pem")
    audit, routes = output / "audit.jsonl", output / "routes.json"
    with ExitStack() as stack:
        old = stack.enter_context(tls_fixture(leaf, handler=HttpOne))
        server = stack.enter_context(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Peer))
        server.observations = []
        server.daemon_threads = True
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(*leaf)
        tls.set_alpn_protocols(["h2"])
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        stack.enter_context(serving(server))
        publish(routes, entry("negotiated", server.server_address[1], {"name": "search", "effect": "READ_ONLY"}, https=True),
                entry("isolated", old, https=True))
        env = {**env_for("", "off"), "MCPGUARD_TOKEN": TOKEN, "MCPGUARD_ROUTE_CONFIG": str(routes),
               "MCPGUARD_UPSTREAM_CA": str(ca[0]), "MCPGUARD_TRACE_LOG": str(audit)}
        auth = {"Authorization": "Bearer " + TOKEN}
        with gateway_process(str(binary), env=env) as port:
            status, catalog = exchange(port, message("tools/list", "catalog"), auth)
            assert status == 200 and {tool["name"] for tool in catalog["result"]["tools"]} == {"negotiated__search", "isolated__search"}
            status, response = exchange(port, message("tools/call", "read", name="negotiated__search", arguments={}), auth)
            assert status == 200 and response["result"]["structuredContent"] == {"transport": "h2"}
            assert exchange(port, message("tools/call", "unknown", name="isolated__search", arguments={"query": "fixture"}), auth)[0] == 200

    observed = [(span["attributes"].get("mcp.upstream.name"), span["attributes"].get("network.protocol.version"))
                for span in read_rows([audit]) if span["event"] == "mcp.upstream.request"]
    assert {version for upstream, version in observed if upstream == "negotiated"} == {"2"}, observed
    assert {version for upstream, version in observed if upstream == "isolated"} == {"1.1"}, observed
    assert [item["method"] for item in server.observations] == ["tools/list", "tools/call"]
    report = {"http2_server_library": version("h2"), "peer_observations": server.observations, "gateway_observations": observed}
    write(output / "report.json", report)
    write(output / "manifest.json", {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
        "runner_sha256": digest(Path(__file__)), "sha256": {item.name: digest(item) for item in output.iterdir()}})
    print(json.dumps(report))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    args.output.mkdir()
    with tempfile.TemporaryDirectory(prefix="s9-http2-") as native:
        verify(args.gateway.resolve(strict=True), args.output, Path(native))
