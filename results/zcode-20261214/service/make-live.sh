#!/usr/bin/env bash
# Isolated startup, temporary state and ports. No client model or user credentials.
set -euo pipefail
umask 077
out=$(cd "$(dirname "$0")" && pwd)
cd "$out/../../.."
export PYTHONDONTWRITEBYTECODE=1 PATH="$HOME/node22/bin:$PATH"
stage=$(mktemp -d "$HOME/.cache/mcpguard/live-make-XXXXXX")
printf '%s\n' "$stage" > "$out/isolated-root.txt"
mkdir "$stage/source"
tar --exclude='node_modules' --exclude='dist' --exclude='__pycache__' -cf - \
    Makefile CMakeLists.txt src include configs servers agents tools tests web-admin | tar -C "$stage/source" -xf -
cd "$stage/source"
find . -type f -print0 | sort -z | xargs -0 sha256sum > "$out/make-live-inputs.sha256"
npm --prefix web-admin ci --offline --no-audit --no-fund
export BUILD_DIR="$stage/build"
python3 -B - "$out" "$stage" <<'PY'
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from hashlib import sha256
from pathlib import Path
import json, os, signal, socket, subprocess, sys, time

out, stage = map(Path,sys.argv[1:])
with ExitStack() as stack:
    listeners = [stack.enter_context(closing(socket.socket())) for _ in range(4)]
    for sock in listeners:
        sock.bind(("127.0.0.1",0))
    ports = [sock.getsockname()[1] for sock in listeners]
state = stage / "state"
args = ["make","live",f"LIVE_ARGS=--enroll --state-dir {state} --port {ports[0]} --admin-port {ports[1]} --metrics-port {ports[2]} --probe-port {ports[3]}"]
print("Invoking",args,flush=True)
proc = subprocess.Popen(args,start_new_session=True)
try:
    deadline=time.monotonic()+180
    while not (state/"current.json").exists():
        assert proc.poll() is None and time.monotonic()<deadline,"startup or make failed"
        time.sleep(.15)
    meta = json.loads((state/"current.json").read_bytes())
    live=meta["pid"]
    pidfd=os.pidfd_open(live)
    assert os.getpgid(live)==proc.pid and b"tools.live" in Path(f"/proc/{live}/cmdline").read_bytes()
    assert os.getpgid(meta["gateway_pid"])==proc.pid
    reader = (state/"reader.token").read_text().strip()
    def fetch(path):
        with closing(HTTPConnection("127.0.0.1",ports[1],timeout=5)) as web:
            web.request("GET",path,headers={"Authorization":"Bearer "+reader} if path not in assets else {})
            reply=web.getresponse()
            assert reply.status==200
            return reply.read()
    assets={"/":"index.html","/assets/main.js":"assets/main.js","/assets/main.css":"assets/main.css"}
    view=json.loads(fetch("/state"))
    assert view["live_calls"] and view["control_epoch"]==meta["epoch"]
    sizes={}
    for path,name in assets.items():
        content=fetch(path)
        assert content==(Path("web-admin/dist")/name).read_bytes()
        sizes[path]=dict(bytes=len(content),sha256=sha256(content).hexdigest())
    feed=json.loads(fetch("/calls"))
    assert [(r["method"], r["request_id"]) for r in feed["calls"]]==[("tools/list","live-initial-enrollment")]
    time.sleep(1)
    assert json.loads(fetch("/calls"))==feed
    signal.pidfd_send_signal(pidfd,signal.SIGTERM)
    os.close(pidfd)
    assert proc.wait(timeout=16)==0
    assert not (state/"current.json").exists()
    for port in ports:
        with closing(socket.socket()) as sock:
            assert sock.connect_ex(("127.0.0.1",port))!=0
    report=dict(epoch=meta["epoch"],asset_hashes=sizes,exit=proc.returncode,automatic_tools_call=0,
                startup_tools_list=1,ports_released=True,binary_sha256=sha256((stage/"build/mcpguard").read_bytes()).hexdigest())
    with (out/"make-live.json").open("x") as stream:
        json.dump(report,stream,indent=2)
        stream.write("\n")
finally:
    if proc.poll() is None and os.getpgid(proc.pid)==proc.pid:
        os.killpg(proc.pid,signal.SIGTERM)
        proc.wait(timeout=15)
PY
sha256sum --quiet -c "$out/make-live-inputs.sha256"
echo "make live and static resources verified"
