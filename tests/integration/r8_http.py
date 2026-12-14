"""Forward one client request over HTTP inside the same WSL network namespace as the fixture."""
from http.client import HTTPConnection
import json
import os
import sys


if os.getuid() != 1001:
    raise PermissionError("Unexpected WSL account")
request = json.loads(sys.stdin.buffer.read(16384))
connection = HTTPConnection("127.0.0.1", request["port"], timeout=3.5)
try:
    connection.request("POST", "/mcp", request["body"].encode(), request["headers"])
    reply = connection.getresponse()
    print(json.dumps({"status": reply.status, "body": json.loads(reply.read(131072))}))
finally:
    connection.close()
