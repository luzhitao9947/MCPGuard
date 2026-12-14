"""Run MCPGuard across private Linux namespaces with one faulted veth direction."""
import argparse
import asyncio
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from agents.deterministic import VERSION, message
from servers.documents import DocumentsHandler


AGENT_RELAY = ("10.203.1.1", 18080)
UPSTREAM = ("10.203.2.2", 18081)
PROFILES = {
    "delay": ["delay", "80ms"],
    "jitter": ["delay", "80ms", "10ms"],
    "loss": ["loss", "100%"],
    "loss-window": ["loss", "99.9%"],
    "delay-timeout": ["delay", "2400ms"],
    "duplicate": ["duplicate", "25%"],
    "reorder": ["delay", "20ms", "reorder", "25%", "50%"],
    "rate": ["rate", "128kbit"],
    "link-down": None,
}


def command(*args):
    return subprocess.check_output(args, text=True, timeout=8)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    if process.stdout:
        process.stdout.close()


def start(stack, argv, env=None):
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=env)
    stack.callback(stop, process)
    if not select.select([process.stdout], [], [], 15)[0]:
        raise RuntimeError(f"Timed out waiting for {argv[0]}")
    line = process.stdout.readline().strip()
    if not line:
        raise RuntimeError(f"{argv[0]} exited before readiness")
    return process, line


def python_code(expression, *args):
    return [sys.executable, "-B", "-c", "from network_lab.run import " + expression, *map(str, args)]


def ns(pid, *args):
    return ["nsenter", "-t", str(pid), "-n", "--", *args]


def namespace(stack, local, peer, subnet):
    keeper, _ = start(stack, ["unshare", "--net", *python_code("keep; keep()")])
    command("ip", "link", "add", local, "type", "veth", "peer", "name", peer)
    command("ip", "link", "set", peer, "netns", str(keeper.pid))
    command("ip", "addr", "add", f"{subnet}.1/30", "dev", local)
    command("ip", "link", "set", local, "up")
    command(*ns(keeper.pid, "ip", "link", "set", "lo", "up"))
    command(*ns(keeper.pid, "ip", "addr", "add", f"{subnet}.2/30", "dev", peer))
    command(*ns(keeper.pid, "ip", "link", "set", peer, "up"))
    return keeper.pid


def keep():
    print("ready", flush=True)
    while True:
        time.sleep(60)


def serve():
    with ThreadingHTTPServer(UPSTREAM, DocumentsHandler) as server:
        print("ready", flush=True)
        server.serve_forever()


async def copy(reader, writer):
    while block := await reader.read(16384):
        writer.write(block)
        await writer.drain()
    writer.write_eof()


async def relay(local_host, local_port, remote_host, remote_port):
    active = 0

    async def transfer(reader, writer):
        nonlocal active
        if active >= 8:
            writer.close()
            return
        active += 1
        remote_writer = None
        tasks = []
        try:
            async with asyncio.timeout(8):
                remote_reader, remote_writer = await asyncio.open_connection(remote_host, remote_port, limit=32768)
                tasks = [asyncio.create_task(copy(reader, remote_writer)),
                         asyncio.create_task(copy(remote_reader, writer))]
                await asyncio.gather(*tasks)
        except (OSError, TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            for stream in (writer, remote_writer):
                if stream:
                    stream.close()
            active -= 1

    async with await asyncio.start_server(transfer, local_host, local_port, limit=32768) as server:
        print(server.sockets[0].getsockname()[1], flush=True)
        await server.serve_forever()


def run_relay():
    local, port, remote, target = sys.argv[1:]
    asyncio.run(relay(local, int(port), remote, int(target)))


def probe():
    payload = message("tools/call", "veth-lab", name="documents__search", arguments={"query": "\u95f8\u95e8"})
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call",
               "Mcp-Name": "documents__search", "Connection": "close"}
    started = time.monotonic_ns()
    with closing(HTTPConnection(*AGENT_RELAY, timeout=6)) as connection:
        connection.request("POST", "/mcp", json.dumps(payload), headers)
        response = connection.getresponse()
        body = json.loads(response.read())
        assert body["id"] == "veth-lab"
        result = {"status": response.status, "elapsed_ms": (time.monotonic_ns() - started) / 1e6}
        carrier = response.getheader("traceparent")
        if carrier:
            result["trace_id"] = carrier.split("-")[1]
        if response.status == 200:
            result["document"] = body["result"]["structuredContent"]["hits"][0]["id"]
        else:
            result["rpc_error"] = body["error"]["code"]
        print(json.dumps(result))


def qdisc():
    return json.loads(command("tc", "-s", "-j", "qdisc", "show", "dev", "mg-up"))


def isolated(binary, profile, original_namespace, trace_file=""):
    if os.readlink("/proc/self/ns/net") == original_namespace:
        raise RuntimeError("Network experiment requires a private namespace")
    with ExitStack() as stack:
        command("ip", "link", "set", "lo", "up")
        upstream = namespace(stack, "mg-up", "mg-srv", "10.203.2")
        agent = namespace(stack, "mg-agent", "mg-cli", "10.203.1")
        start(stack, ns(upstream, *python_code("serve; serve()")))
        _, port = start(stack, python_code("run_relay; run_relay()", "127.0.0.1", 0, *UPSTREAM))
        env = {key: value for key, value in os.environ.items() if not key.startswith("MCPGUARD_")}
        if trace_file:
            env["MCPGUARD_TRACE_LOG"] = trace_file
        _, line = start(stack, [binary, "0", port], env)
        gateway_port = int(line.rsplit(":", 1)[-1])
        start(stack, python_code("run_relay; run_relay()", *AGENT_RELAY, "127.0.0.1", gateway_port))

        def sample():
            return json.loads(command(*ns(agent, *python_code("probe; probe()"))))

        baseline = sample()
        assert baseline["status"] == 200 and baseline["document"] == "DOC-001", baseline
        try:
            if profile == "link-down":
                command("ip", "link", "set", "mg-up", "down")
            else:
                command("tc", "qdisc", "add", "dev", "mg-up", "root", "netem", *PROFILES[profile])
            before = qdisc()
            faulted = sample()
            after = qdisc()
            if profile == "delay":
                assert faulted["status"] == 200 and faulted["elapsed_ms"] >= 70, faulted
            if profile == "link-down":
                assert faulted["status"] in (502, 503, 504), faulted
            if profile in ("loss", "loss-window"):
                assert faulted["status"] in (502, 503, 504) and any(item.get("drops", 0) for item in after), after
            elif profile == "delay-timeout":
                assert faulted["status"] == 504 and any(item["kind"] == "netem" and
                    (item.get("packets", 0) or item.get("backlog", 0) or item.get("qlen", 0)) for item in after), after
            elif profile != "link-down":
                assert any(item["kind"] == "netem" and item.get("packets", 0) > 0 for item in after), after
        finally:
            if profile == "link-down":
                command("ip", "link", "set", "mg-up", "up")
            elif any(item["kind"] == "netem" for item in qdisc()):
                command("tc", "qdisc", "del", "dev", "mg-up", "root")
        recovered = sample()
        assert recovered["status"] == 200 and recovered["document"] == "DOC-001", recovered
        return {"profile": profile, "baseline": baseline, "faulted": faulted, "recovered": recovered,
                "qdisc_before": before, "qdisc_after": after}


def child():
    print(json.dumps(isolated(*sys.argv[1:])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True, type=Path)
    parser.add_argument("--profile", choices=PROFILES, default="delay")
    parser.add_argument("--trace-file", type=Path)
    args = parser.parse_args()
    binary = str(args.gateway.resolve(strict=True))
    trace_file = ""
    if args.trace_file:
        trace = args.trace_file.resolve()
        trace.touch(exist_ok=False, mode=0o600)
        trace_file = str(trace)
    original = os.readlink("/proc/self/ns/net")
    result = subprocess.run(["unshare", "--user", "--map-root-user", "--net", "--pid", "--fork",
                             "--kill-child", "--mount-proc", *python_code("child; child()", binary, args.profile, original, trace_file)],
                            check=False, timeout=60)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
