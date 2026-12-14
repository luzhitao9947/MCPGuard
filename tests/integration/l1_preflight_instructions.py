"""Profile a local catalogue lookup and a tool call on a scoped Callgrind child."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import select
import shutil
import subprocess
import tempfile
from time import sleep

from m1 import documents_server
from m4 import env_for
from agents.deterministic import exchange, message
from servers.documents import DocumentsHandler
from tools.v2_stream_experiment import digest, tree_hash
from u3_multitool import approval
from u3_registry import TOKEN, entry, pins, publish


CALLS = 5
TOOL = "documents__search"
METHODS = ("tools/list", "tools/call")
SYMBOLS = ("security_pin_prepare", "security_pin_check", "baseline_observe_pin", "security_schema_matches",
           "security_schema_supported", "security_inspect", "mcp_parse", "assess_definition", "call_checked",
           "preflight_meta", "upstream_submit", "finish_branch", "approval_submit", "tool_digest")


class Peer(DocumentsHandler):
    requests = []

    def dispatch(self, request):
        self.requests.append([request["id"], request["method"]])
        super().dispatch(request)


def invoke(port, method, identity):
    params = {"name": TOOL, "arguments": {"query": "闸门"}} if method == "tools/call" else {}
    status, reply = exchange(port, message(method, identity, **params), {"Authorization": "Bearer " + TOKEN}, timeout=10)
    assert status == 200 and reply["id"] == identity
    if method == "tools/list":
        if identity != "enroll":
            assert [tool["name"] for tool in reply["result"]["tools"]] == [TOOL]
    else:
        assert reply["result"]["structuredContent"]["hits"][0]["id"] == "DOC-001"


def annotate(path, output):
    events = path.read_text(encoding="utf-8").splitlines()
    assert "events: Ir" in events
    total = int(next(line.split()[1] for line in events if line.startswith("summary:")))
    assert total > 0
    result = {}
    for measurement, inclusive in (("inclusive_ir", "yes"), ("self_ir", "no")):
        raw = subprocess.check_output(["callgrind_annotate", "--auto=no", "--show=Ir", "--show-percs=no",
                                       "--threshold=100", f"--inclusive={inclusive}", str(path)], text=True, timeout=30)
        (output / (measurement + ".txt")).write_text(raw, encoding="utf-8")
        counts = Counter()
        for line in raw.splitlines():
            match = re.match(r"^\s*([\d,]+)\s+[^:]*:([a-zA-Z_0-9]+)(?:\.[\w.]*)?(?:\s|$)", line)
            if match and match[2] in SYMBOLS:
                counts[match[2]] += int(match[1].replace(",", ""))
        result[measurement] = dict(counts)
    return {"requests": CALLS, "total_ir": total, "mean_ir": total / CALLS, **result}


def profile(binary, source, root, output, mode):
    output.mkdir()
    database = root / "pins.sqlite"
    settings = {**env_for("", "off"), "MCPGUARD_SECURITY": mode, "MCPGUARD_TOKEN": TOKEN,
                "MCPGUARD_ROUTE_CONFIG": str(source / "routes.json")}
    if mode == "full":
        settings.update(MCPGUARD_POLICY=str(source / "policy.json"), MCPGUARD_BASELINES=str(database))
    raw = root / (mode + ".callgrind")
    command = ["valgrind", "--tool=callgrind", "--instr-atstart=no", "--cache-sim=no", "--branch-sim=no",
               "--separate-threads=no", f"--callgrind-out-file={raw}", str(binary), "0"]
    profiles = {}
    with (output / "callgrind.log").open("w", encoding="utf-8") as log, subprocess.Popen(
            command, env=settings, text=True, stdout=subprocess.PIPE, stderr=log) as gateway:
        def control(flag):
            subprocess.run(["callgrind_control", flag, str(gateway.pid)], stdout=log, stderr=log, check=True, timeout=20)

        try:
            assert select.select([gateway.stdout], [], [], 20)[0]
            port = int(gateway.stdout.readline().strip().rsplit(":", 1)[1])
            if mode == "full":
                invoke(port, "tools/list", "enroll")
                approval(str(binary), database, TOOL, pins(database, "@registry/" + TOOL, 0)[1])
            control("--instr=on")
            for index in range(3):
                for method in METHODS:
                    invoke(port, method, f"warm-{index}")
                    sleep(.05)
            for number, method in enumerate(METHODS, 1):
                name = method.split("/")[1]
                folder = output / name
                folder.mkdir()
                Peer.requests.clear()
                control("--zero")
                for index in range(CALLS):
                    invoke(port, method, f"request-{index}")
                    sleep(.05)
                control("--dump=" + name)
                expected = ["tools/list", "tools/call"] if method == "tools/call" and mode == "full" else [method]
                assert Peer.requests == [[f"request-{index}", call] for index in range(CALLS) for call in expected]
                (folder / "upstream.json").write_text(json.dumps(Peer.requests, indent=2) + "\n", encoding="utf-8")
                shutil.copyfile(Path(str(raw) + f".{number}"), folder / "instructions.callgrind")
        finally:
            gateway.terminate()
            assert gateway.wait(timeout=15) == 0
    for name in ("list", "call"):
        profiles[name] = annotate(output / name / "instructions.callgrind", output / name)
    return profiles


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("gateway", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--expected-sha256", required=True)
    args = cli.parse_args()
    binary = args.gateway.resolve(strict=True)
    if digest(binary) != args.expected_sha256:
        raise ValueError("Release binary hash differs from planned build")
    output = args.output.resolve()
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="l1-profile-") as native, documents_server(Peer) as peer:
        root = Path(native)
        publish(output / "routes.json", entry("documents", peer))
        (output / "policy.json").write_text('{"rules":[]}\n', encoding="utf-8")
        report = {mode: profile(binary, output, root, output / mode, mode) for mode in ("off", "full")}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    manifest = {"gateway_sha256": digest(binary), "source_tree_sha256": tree_hash(),
                "runner_sha256": digest(Path(__file__)), "valgrind": subprocess.check_output(["valgrind", "--version"], text=True).strip(),
                "sha256": {p.relative_to(output).as_posix(): digest(p) for p in output.rglob("*") if p.is_file()}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))
