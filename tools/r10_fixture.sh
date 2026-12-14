#!/usr/bin/env bash
# Supply the archived R5 data in a separate copy of the frozen source, never in the measurement tree.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
d=$(realpath -m "$1")
mkdir "$d"
exec > "$d/log.txt" 2>&1
trap 'code=$?; echo "$code" > "$d/exit.txt"' EXIT
export PYTHONDONTWRITEBYTECODE=1
work=$(mktemp -d "$HOME/.cache/mcpguard/r10-fixture-XXXXXX")
echo "$work" > "$d/stage.txt"
python3 -B - "$work/source" "$d" <<'PY'
import json,sys,shutil
from pathlib import Path
from hashlib import sha256
target,out=map(Path,sys.argv[1:])
src=Path(Path('results/r4-build-20261214/source.txt').read_text().strip())
frozen=Path('results/r4-build-20261214/source.sha256')
def copy(root,name,h):
    path=target/name
    path.parent.mkdir(exist_ok=True,parents=True)
    shutil.copyfile(root/name,path)
    assert sha256(path.read_bytes()).hexdigest()==h,name
for line in frozen.read_text().splitlines():
    h,name=line.split('  ',1)
    copy(src,name,h)
folder=Path("results/r5-validation-20261214/source")
manifest=folder/"manifest.json"
expected=json.loads(manifest.read_bytes())["sha256"]
expected["manifest.json"]=sha256(manifest.read_bytes()).hexdigest()
for name,h in expected.items():
    copy(Path.cwd(),folder/name,h)
(out/'fixture.sha256').write_text("".join(f"{h}  {folder/name}\n" for name,h in sorted(expected.items())))
PY
(cd "$work/source"; sha256sum -c "$root/results/r4-build-20261214/source.sha256" "$d/fixture.sha256") > "$d/check.log"
for mode in Release Debug; do
    sanitize=OFF
    if [[ "$mode" == Debug ]]; then sanitize=ON; fi
    cmake -S "$work/source" -B "$work/$mode" -DCMAKE_BUILD_TYPE="$mode" -DMCPGUARD_SANITIZE="$sanitize"
    ctest --test-dir "$work/$mode" --no-tests=error -V -R '^r5\.sampling$' > "$d/$mode.log" 2>&1
done
date -Is > "$d/finished.txt"
