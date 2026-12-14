"""Check ordinary HTTP persistence, chunking and stalled delivery on loopback."""
from contextlib import closing
from http.client import HTTPConnection
import json
import socket
import sys
import time

from m1 import documents_server, gateway_process
from agents.deterministic import VERSION, message


def verify(port):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Mcp-Method": "ping", "MCP-Protocol-Version": VERSION}
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as client:
        for identity in ("keep-one", "keep-two"):
            client.request("POST", "/mcp", json.dumps(message("ping", identity)), headers)
            reply = client.getresponse()
            assert reply.status == 200 and json.loads(reply.read())["id"] == identity
            if identity == "keep-one":
                original_socket = client.sock
                assert original_socket is not None
        assert client.sock is original_socket
        payload = json.dumps(message("ping", "chunked")).encode()
        client.request("POST", "/mcp", (payload[:23], payload[23:]), headers, encode_chunked=True)
        reply = client.getresponse()
        assert reply.status == 200 and json.loads(reply.read())["id"] == "chunked"
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as client:
        client.request("POST", "/mcp", json.dumps(message("ping", "bad-authority")), {**headers, "Host": "local host"})
        reply = client.getresponse()
        assert reply.status == 400 and reply.getheader("Connection").lower() == "close"
        reply.read()
    with socket.create_connection(("127.0.0.1", port), timeout=7) as stalled:
        request = "POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\n"
        request += "".join(f"{name}: {value}\r\n" for name, value in headers.items()) + "\r\n"
        started = time.monotonic()
        stalled.sendall(request.encode() + b"{")
        received = stalled.recv(128)
        elapsed = time.monotonic() - started
        assert not received or received.startswith((b"HTTP/1.1 400", b"HTTP/1.1 408")), received
        assert 3 <= elapsed <= 7, elapsed
    print(json.dumps({"keep_alive": True, "chunked": True, "invalid_authority_400": True,
                      "incomplete_body_closed_seconds": round(elapsed, 3)}))


if __name__ == "__main__":
    with documents_server() as upstream, gateway_process(sys.argv[1], upstream) as gateway:
        verify(gateway)
