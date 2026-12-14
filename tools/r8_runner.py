"""Same-user, non-administrator Windows controller for local, offline R8 measurements."""
import argparse
import csv
import ctypes
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic, sleep
import traceback


ROOT = Path(__file__).resolve().parents[1]
OLD = ROOT.parent / "MCPGuard"
RUNTIME = OLD / "build/l8-local-cpu-20261213"
MODEL = Path(r"\\wsl.localhost\Ubuntu-24.04\home\lzt\.cache\mcpguard\u7-model-evidence\qwen2.5-0.5b-instruct-q4_k_m.gguf")
WEIGHTS = "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db"
RUNTIME_HASH = "5522f2ae9832a0c783662893f677852bcc6e901f1fd4b1b0a13a9e360efbf7a2"
ADDON_HASH = "ee56ff6f721837f971025f35c70fa44fd0b4c394c200934a3b56b02bd6b4c3fd"
SYSTEM = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
WSL = [str(SYSTEM / "wsl.exe"), "-d", "Ubuntu-24.04", "--exec"]
GATEWAY_SHA = "2da4b7a44b083a9d15c2ce110cfc2eac537e4e502634f0bc09a300f934d8335c"
SOURCES = ("tools/r8_runner.py", "tools/r8_claims.mjs", "tools/r8_scoring.py", "tests/integration/r8_http.py", "docs/r8-protocol.md",
           "tools/diagnostic_evidence.mjs", "tests/integration/r8_roles.py", "tests/integration/u7_local_model_workflow.py",
           "tests/integration/s2_principals.py", "servers/network_diagnostics.py", "agents/model_claims.py")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, item):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(item, stream, indent=2, allow_nan=False)
        stream.write("\n")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def identity():
    previous = read(OLD / "results/l8-role-supervisor-20261213/standard-identity.json")
    info = subprocess.check_output([str(SYSTEM / "whoami.exe"), "/user", "/fo", "csv", "/nh"])
    _, sid = next(csv.reader(info.decode("ascii", errors="replace").splitlines()))
    require(not ctypes.windll.shell32.IsUserAnAdmin() and
            sha256(sid.encode("ascii")).hexdigest() == previous["user_sid_sha256"], "Use the same standard user")
    uid = subprocess.check_output([*WSL, "id", "-u"], timeout=60).decode("ascii").strip()
    require(uid == previous["wsl_uid"] == "1001", "Wrong WSL account")
    library = RUNTIME / "node_modules/node-llama-cpp/package.json"
    binary = RUNTIME / "node_modules/@node-llama-cpp/win-x64/bins/win-x64/llama-addon.node"
    require(read(library)["version"] == "3.22.3" and digest(RUNTIME / "package-lock.json") == RUNTIME_HASH and
            digest(binary) == ADDON_HASH, "Unrecognized local CPU runtime")
    require(MODEL.stat().st_size == 491400032 and digest(MODEL) == WEIGHTS, "Unrecognized Qwen weights")
    return dict(same_user=True, elevated=False, wsl_uid=uid, model_sha256=WEIGHTS,
                native_addon_sha256=ADDON_HASH, runtime_lock_sha256=RUNTIME_HASH, version="3.22.3")


def measure(folder, group, binary, prior):
    sys.path[:0] = [str(ROOT / "tests/integration"), str(ROOT / "tools"), str(ROOT)]
    from s2_principals import ALPHA, BETA
    from r8_scoring import score
    os.chdir(ROOT)
    actual = subprocess.check_output([*WSL, "sha256sum", binary], timeout=60).split()[0].decode("ascii")
    require(actual == GATEWAY_SHA, "Unrecognized frozen C gateway")
    inputs = {name: digest(ROOT / name) for name in SOURCES}
    node = Path(shutil.which("node"))
    inputs["node_exe"] = digest(node)
    if group in ("validation", "holdout"):
        required = "development" if group == "validation" else "validation"
        previous = read(prior / "manifest.json")
        require(previous["group"] == required and (prior / "exit.txt").read_text().strip() == "0" and
                previous["inputs"] == inputs and all(digest(prior / p) == h for p, h in previous["sha256"].items()),
                "Previous phase or frozen input mismatch")
    write(folder / "inputs.json", {"group": group, "inputs": inputs, "gateway": actual})
    linux = subprocess.check_output([*WSL, "wslpath", "-a", str(folder)], timeout=30).decode("utf-8").strip()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCPGUARD_", "NODE_", "PYTHON"))}
    env.update(NODE_LLAMA_CPP_SKIP_DOWNLOAD="1", HF_HUB_OFFLINE="1")
    with (folder / "gateway.log").open("xb") as log:
        service = subprocess.Popen([*WSL, "python3", "-B", "tests/integration/r8_roles.py", binary,
                                    group, linux + "/network"], stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        try:
            deadline = monotonic() + 120
            while b"R8 ready" not in (folder / "gateway.log").read_bytes().replace(b"\x00", b""):
                require(service.poll() is None and monotonic() < deadline, "WSL fixtures did not start")
                sleep(.25)
            call = {"endpoints": read(folder / "network/endpoints.json"), "observer": ALPHA, "executor": BETA}
            with (folder / "raw.jsonl").open("xb") as raw, (folder / "node.log").open("xb") as errors:
                child = subprocess.run([str(node), "tools/r8_claims.mjs", str(RUNTIME), str(MODEL)],
                                       input=json.dumps(call).encode(), env=env, cwd=ROOT, stdout=raw, stderr=errors,
                                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=1080)
            require(not child.returncode and service.poll() is None, "Model exit or fixture lifetime")
        finally:
            if (folder / "network").is_dir():
                (folder / "network/done").touch()
            service.wait(timeout=60)
        require(not service.returncode, "Fixture shutdown")
    require(all(digest(ROOT / name) == inputs[name] for name in SOURCES), "Inputs changed during trial")
    score(folder, group)
    write(folder / "manifest.json", dict(group=group, inputs=inputs, gateway_sha256=actual,
          sha256={p.relative_to(folder).as_posix(): digest(p) for p in sorted(folder.rglob("*")) if p.is_file()}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("identity", "development", "validation", "holdout"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--gateway")
    parser.add_argument("--prior", type=Path)
    args = parser.parse_args()
    folder = args.output.resolve()
    require(folder.parent == ROOT / "results" and folder.name.startswith("r8-"), "New R8 result directory required")
    folder.mkdir()
    code = 1
    try:
        write(folder / "identity.json", identity())
        if args.action != "identity":
            measure(folder, args.action, args.gateway, args.prior)
        code = 0
    except Exception:
        (folder / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        (folder / "exit.txt").write_text(f"{code}\n", encoding="ascii")
    sys.exit(code)
