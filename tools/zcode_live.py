"""Windows launcher for the installed ZCode CLI. ZCode speaks HTTP to MCPGuard directly."""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import subprocess
import sys
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = Path.home() / "ZCodeProject" / "MCPGuard-Live"
CLI_HOME = Path.home() / ".zcode/cli"
ACCOUNT = CLI_HOME / "mcpguard-account"
PROFILE = CLI_HOME / "mcpguard-individual.json"
TOOLS = ["mcp__mcpguard__metrics_sample", "mcp__mcpguard__diagnostics_probe"]
DISABLED = ("Bash,Read,Write,Edit,Glob,Grep,WebFetch,WebSearch,Task,Agent,ComputerUse,Browser,PowerShell,"
            "NotebookEdit,MultiEdit,Skill,TaskOutput,TaskStop,js,js_reset,js_add_node_module_dir,"
            "mcp__node_repl__js,mcp__node_repl__js_reset,mcp__node_repl__js_add_node_module_dir")


def read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def setup(distro, update=False):
    user = read(CLI_HOME / "config.json")
    if "mcpguard" in user.get("mcp", {}).get("servers", {}):
        raise ValueError("A same-name user server takes precedence. Review the existing user configuration.")
    path = WORKSPACE / ".zcode/config.json"
    if path.resolve().is_relative_to(ROOT) or path.is_symlink():
        raise ValueError("Use a private workspace outside the source checkout")
    other = read(WORKSPACE / "zcode.json")
    if "mcpguard" in other.get("mcp", {}).get("servers", {}):
        raise ValueError("Another project configuration already declares mcpguard")
    before = path.read_bytes() if path.exists() else None
    config = json.loads(before) if before else {}
    servers = config.setdefault("mcp", {}).setdefault("servers", {})
    template = read(ROOT / "configs/zcode-mcpguard.example.json")["mcp"]["servers"]["mcpguard"]
    output = subprocess.check_output(["wsl.exe", "-d", distro, "--cd", "~", "--exec", "cat",
                                      ".local/state/mcpguard-live/data.token"], timeout=45)
    key = output.decode("ascii").strip()
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid data-plane credential. Start make live in this WSL distribution first.")
    template["headers"]["Authorization"] = "Bearer " + key
    if "mcpguard" in servers and servers["mcpguard"] != template and not update:
        raise ValueError("Existing mcpguard entry differs. Review it before setup --update.")
    servers["mcpguard"] = template
    config.setdefault("features", {})["mcp"] = True
    if before is None:
        config["plugins"] = {"enabled": False}
        config["features"].update(memory=False, subagent=False, skill=False)
        config["permission"] = {"allowedTools": TOOLS}
    if before is None or json.loads(before) != config:
        path.parent.mkdir(exist_ok=True, parents=True)
        temp = path.with_name("config." + secrets.token_hex(8) + ".tmp")
        try:
            with temp.open("x", encoding="utf8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
            if (path.read_bytes() if path.exists() else None) != before:
                raise ValueError("Workspace changed during setup")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    print("Workspace:", WORKSPACE)
    print("Server:", template["url"], template["protocolVersion"], "config:", path)


def cli(install):
    node = shutil.which("node.exe")
    script = install / "resources/glm/zcode.cjs"
    builtin = install / "resources/config/provider/zcode-builtin.json"
    if not node or not script.is_file() or not builtin.is_file():
        raise ValueError("Need Windows Node and ZCode with its bundled CLI. Check --install.")
    if not (WORKSPACE / ".zcode/config.json").is_file():
        raise ValueError("Run setup first")
    # Keep the CLI account separate from the desktop provider selection and API-key profiles.
    ACCOUNT.mkdir(parents=True, exist_ok=True)
    store = ACCOUNT / "store.secret"
    if not store.exists():
        with store.open("x", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
    env = dict(os.environ, ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=str(builtin),
               ZCODE_PERSONAL_PROVIDER_CONFIG_FILE=str(PROFILE), ZCODE_DATA_BASE_DIR=str(ACCOUNT),
               ZCODE_CREDENTIAL_SECRET_FILE=str(store), ZCODE_NO_PROXY="localhost,127.0.0.1")
    if env.get("ZCODE_CREDENTIAL_SECRET"):
        raise ValueError("Conflicting credential-store secret sources")
    return [node, str(script)], env


def inspect(cmd, env, trust):
    # The installed CLI app-server provides the same declaration review and digest-bound
    # trust operation as ZCode. No editing trust records, no exposure of tool-call endpoints.
    proc = subprocess.Popen([*cmd, "app-server", "--stdio", "--surface", "terminal", "--cwd", str(WORKSPACE)],
                            cwd=WORKSPACE, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    replies = queue.Queue(maxsize=64)

    def pump():
        for line in proc.stdout:
            try:
                replies.put(json.loads(line))
            except ValueError:
                continue
        replies.put(None)

    def send(body):
        proc.stdin.write((json.dumps(body) + "\n").encode())
        proc.stdin.flush()

    def call(i, method, **params):
        params["workspace"] = {"workspaceKey": str(WORKSPACE), "workspacePath": str(WORKSPACE)}
        send({"id":i, "method":method, "params":params})
        for _ in range(128):
            row = replies.get(timeout=45)
            if row is None:
                raise RuntimeError("ZCode exited before replying")
            if "id" in row and "method" in row:
                send({"id":row["id"], "error":{"code":-32601, "message":"No external service auth provided"}})
            elif row.get("id") == i:
                if "error" in row:
                    raise RuntimeError("ZCode rejected " + method)
                return row["result"]
        raise RuntimeError("Too many unrelated ZCode events")

    Thread(target=pump, daemon=True).start()
    try:
        status = call(1, "mcp/list")["statuses"].get("mcpguard")
        if not status:
            raise RuntimeError("No mcpguard in effective CLI server catalog")
        cfg = WORKSPACE / ".zcode/config.json"
        review = status.get("workspaceTrust", {})
        expected = read(ROOT / "configs/zcode-mcpguard.example.json")["mcp"]["servers"]["mcpguard"]
        if (review.get("sourcePaths") != [str(cfg)] or not review.get("configuredEnabled") or
                json.loads(review.get("display", "null")) != {"type":"http", "url":expected["url"],
                                                             "headers":["Authorization"]}):
            raise RuntimeError("Expected the private workspace and the fixed loopback declaration")
        if trust and not review["trusted"]:
            decision = call(2, "workspace/mcp/trust", serverName="mcpguard",
                            declarationDigest=review["declarationDigest"], trusted=True)
            if not decision["accepted"]:
                raise RuntimeError("ZCode did not accept the reviewed declaration")
            status = call(3, "mcp/list")["statuses"]["mcpguard"]
        view = {k:status.get(k) for k in ("status","transport","protocolEra","toolCount","failureKind","updatedAt")}
        view.update(trusted=status["workspaceTrust"]["trusted"], source=str(cfg), url=expected["url"])
        print(json.dumps(view, indent=2))
        return 0 if view["status"] == "connected" and view["trusted"] and view["protocolEra"] == "modern" else 1
    finally:
        proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["setup", "status", "trust", "login", "ask"])
    parser.add_argument("--install", type=Path, default=Path("D:/ZCode"))
    parser.add_argument("--distro", default="Ubuntu-24.04")
    parser.add_argument("--update", action="store_true", help="replace a changed mcpguard workspace entry")
    parser.add_argument("--prompt")
    parser.add_argument("--guarded", action="store_true", help="one non-interactive diagnostic in the dedicated workspace")
    parser.add_argument("--resume")
    args = parser.parse_args()
    if args.action == "setup":
        setup(args.distro, args.update)
        sys.exit(0)
    command, environment = cli(args.install)
    if args.action in {"status", "trust"}:
        sys.exit(inspect(command, environment, args.action == "trust"))
    if args.action == "login":
        command.extend(["login", "bigmodel", "--no-browser"])
    else:
        if not args.prompt:
            parser.error("ask needs --prompt")
        if args.guarded:
            local = read(WORKSPACE / ".zcode/config.json")
            server = local.get("mcp", {}).get("servers", {})
            expected = read(ROOT / "configs/zcode-mcpguard.example.json")["mcp"]["servers"]["mcpguard"]
            if (set(server) != {"mcpguard"} or any(server["mcpguard"].get(k) != expected[k] for k in
                    ("type", "enabled", "url", "protocolVersion")) or local.get("permission", {}).get("allowedTools") != TOOLS
                    or read(CLI_HOME / "config.json").get("mcp", {}).get("servers")):
                raise ValueError("Guarded diagnostic requires the dedicated loopback-only workspace")
        command.extend(["--cwd", str(WORKSPACE), "--mode", "guarded" if args.guarded else "build", "--disallowed-tools", DISABLED,
                        "--no-color", "--json", "-p", args.prompt])
        if args.resume:
            command.extend(["--resume", args.resume])
    sys.exit(subprocess.call(command, cwd=WORKSPACE, env=environment))
