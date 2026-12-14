#!/usr/bin/env bash
# Qualify a frozen gateway using the accepted short probe. No endurance claim.
set -euo pipefail
umask 077
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
d=$(realpath -m "$1")
source=$(realpath "$2")
frozen=$(realpath "$3")
receipt=$(realpath "$4")
web=$(realpath "$5")
schema=$(realpath "$6")
mkdir "$d"
exec >"$d/process.log" 2>&1
trap 'rc=$?; echo "$rc" > "$d/exit.txt"' EXIT
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
export MCPGUARD_TEST_STARTUP_SECONDS=45
work=$(mktemp -d "$HOME/.cache/mcpguard/r10-gate-XXXXXX")
echo "$work" > "$d/stage.txt"
date -Is > "$d/start.txt"
cat /proc/sys/kernel/random/boot_id > "$d/boot-id.txt"
sha256sum "$schema" "$0" tools/dependency_inventory.py tests/integration/r10_finish_lock.py > "$d/inputs.sha256"
cp "$frozen" "$d/source.sha256"
(cd "$source" && sha256sum -c "$frozen") > "$d/freeze-check.log"
sha=$(python3 -B - "$source" "$frozen" "$receipt" "$web" <<'PY'
from pathlib import Path
from hashlib import sha256
import json,sys
src, frozen, r9, web = map(Path,sys.argv[1:])
def sha(path):
    return sha256(path.read_bytes()).hexdigest()
receipt=json.loads((r9/'exit.json').read_bytes())
run=json.loads((r9/'validation.log').read_bytes())
assert receipt['state']=='probe_verified' and run['scope']=='probe' and run['seconds']==60
assert receipt['experiment']==receipt['validation']==0 and run['planned']==run['sent']==120
assert run['observed']==json.loads((r9.parent/'replay.json').read_bytes())['observed']
assert sha(src/'Release/mcpguard')==run['gateway_sha256']
frozen_names=set()
for line in frozen.read_text().splitlines():
    h,name=line.split('  ',1)
    frozen_names.add(name)
    # Updated long-window runner and the release metadata tool do not enter CMake targets.
    if name not in {'tests/integration/r9_mixed.py','tools/r9_common.py','tools/r9_validate.py',
                    'tools/dependency_inventory.py'}:
        assert sha(Path(name))==h, name
for folder in ('src','include'):
    assert {p.as_posix() for p in Path(folder).rglob('*') if p.is_file()}=={n for n in frozen_names if n.startswith(folder+'/')}
assets=json.loads((web/'manifest.json').read_bytes())
for section,base in [('inputs',Path('web-admin')),('dist',web/'dist')]:
    assert assets[section] and all(sha(base/n)==h for n,h in assets[section].items())
assert all(s['exit']==0 for s in json.loads((web/'steps.json').read_bytes()).values())
print(run['gateway_sha256'])
PY
)
printf '%s\n' "$sha" > "$d/expected.sha256"
failed=0
step() {
    local label="$1" status=0
    shift
    echo "begin $label $(date -Is)"
    printf '%q ' "$@" >> "$d/commands.txt"
    printf '\n' >> "$d/commands.txt"
    timeout --signal=INT --kill-after=20s 2400s "$@" > "$d/$label.log" 2>&1 || status=$?
    printf '%s\t%d\n' "$label" "$status" >> "$d/steps.tsv"
    if ((status)); then failed=1; fi
    return "$status"
}
for mode in Release Debug; do
    sanitize=OFF
    if [[ "$mode" == Debug ]]; then sanitize=ON; fi
    step "$mode-configure" cmake -S "$source" -B "$work/$mode" -DCMAKE_BUILD_TYPE="$mode" \
        -DMCPGUARD_SANITIZE="$sanitize" -DCMAKE_INSTALL_PREFIX="$work/installed"
    step "$mode-build" cmake --build "$work/$mode" -j2
    (cd "$work"; sha256sum "$mode/mcpguard") >> "$d/binaries.sha256"
    if [[ "$mode" == Release ]]; then
        printf '%s  %s\n' "$sha" "$work/$mode/mcpguard" | sha256sum -c -
    fi
    cp "$work/$mode/CMakeFiles/mcpguard.dir/flags.make" "$d/$mode-flags.txt"
    step "$mode-tests" ctest --test-dir "$work/$mode" --output-on-failure --no-tests=error -j1 || true
    step "$mode-finish" python3 -B tests/integration/r10_finish_lock.py "$work/$mode/mcpguard" "$d/$mode-finish" || true
done
step install cmake --install "$work/Release"
bin="$work/installed/bin/mcpguard"
(cd "$work"; sha256sum installed/bin/mcpguard) >> "$d/binaries.sha256"
step installation python3 -B tests/integration/s11_installed_workflow.py "$bin" || true
step web python3 -B tests/integration/u8_web.py "$bin" "$web/dist" || true
cache="$HOME/.cache/mcpguard"
step legacy "$cache/u2-sdk/bin/python" -B tests/integration/u2_sdk_probe.py --gateway "$bin" || true
for spec in s9_downstream_pagination p7_subscriptions p3_mrtr_registry; do
    step "$spec" "$cache/v21-official-sdk-20261204/bin/python" -B "tests/integration/$spec.py" "$bin" --sdk || true
done
step installed-admission python3 -B tests/integration/r3_admission.py "$bin" || true
step installed-wire python3 -B tests/integration/r4_wire.py "$bin" || true
for target in Release installed; do
    path="$work/Release/mcpguard"
    if [[ "$target" == installed ]]; then path="$bin"; fi
    mkdir "$d/$target-sbom"
    step "$target-inventory" python3 -B tools/dependency_inventory.py "$path" "$d/$target-sbom" --release-24 || continue
    step "$target-spdx" python3 -B -m jsonschema -i "$d/$target-sbom/mcpguard.spdx.json" "$schema" || true
done
(cd "$work"; sha256sum -c "$d/binaries.sha256")
(cd "$source"; sha256sum -c "$frozen") > "$d/after-check.log"
sha256sum -c "$d/inputs.sha256"
date -Is > "$d/finished.txt"
exit "$failed"
