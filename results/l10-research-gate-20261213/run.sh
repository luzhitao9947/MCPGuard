#!/usr/bin/env bash
# The release contains its own source manifest. Never run against a live measurement directory.
set -euo pipefail
d=$(cd "$(dirname "$0")" && pwd)
root=${d%/results/*}
cd "$d"
mkdir claimed
exec > process.log 2>&1
trap 'code=$?; printf "%s\n" "$code" > "$d/exit.txt"' EXIT
date --iso-8601=seconds > start.txt
cat /proc/sys/kernel/random/boot_id > boot-id.txt
printf '%s\n' "$$" > linux-pid.txt
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
freeze=$(cat "$root/results/v23-s11-cancel-freeze-20261212/source.txt")
exec 9>"$freeze/.supervisor-s11-saturation.lock"
flock -n 9 || exit 75
test "$(cat "$root/results/l0-corrected-supervisor-20261213-r2/exit.txt")" = 0
work=$(mktemp -d "$HOME/.cache/mcpguard/l10-check-XXXXXX")
echo "$work" > "$d/stage.txt"
cd "$root"
python3 -B - "$work" "$d" <<'PY'
from pathlib import Path
import json,sys,shutil
from tools.package_v23_acceptance import collect, PROJECT_DIRS, digest
from tools.l0_release_gate import check_hashes
work, out=map(Path, sys.argv[1:])
root=Path.cwd()
target=work/'source'
files=[root/n for n in ('CMakeLists.txt','README.md','Makefile','.env.example')]
for name in PROJECT_DIRS:
    files += list(collect(root / name))
sums={}
for path in sorted(files):
    name=path.relative_to(root)
    if path.name.startswith('.env') and path.name!='.env.example':
        raise ValueError(name)
    new=target/name
    new.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(path,new)
    sums[str(name)]=digest(path)
check_hashes(target,sums)
(out/'source.sha256').write_text("".join(f"{h}  {n}\n" for n,h in sums.items()))
web=Path('results/l6-control-web-20261213')
proof=json.loads((web/'manifest.json').read_bytes())
check_hashes(root,proof['sha256_by_workspace_path'])
for path,h in proof['sha256_by_workspace_path'].items():
    if path.startswith('web-admin/'):
        assert digest(target/path)==h
assert not proof['typecheck_exit'] and not proof['vite_exit'] and proof['tests_passed']==5
print('Identified inputs:',len(sums))
PY
cd "$work/source"
step() {
    local label="$1" status=0
    shift
    echo "begin $label"
    printf '%q ' "$@" >> "$d/commands.txt"
    printf '\n' >> "$d/commands.txt"
    timeout --signal=INT --kill-after=20s 2400s "$@" > "$d/$label.log" 2>&1 || status=$?
    printf '%s\t%d\n' "$label" "$status" >> "$d/steps.tsv"
    if ((status)); then exit "$status"; fi
}
for mode in Release Debug; do
    sanitize=OFF
    if [[ "$mode" == Debug ]]; then sanitize=ON; fi
    step "$mode-configure" cmake -S . -B "$work/$mode" -DCMAKE_BUILD_TYPE="$mode" -DMCPGUARD_SANITIZE="$sanitize" -DCMAKE_INSTALL_PREFIX="$work/installed"
    step "$mode-build" cmake --build "$work/$mode" -j2
    (cd "$work"; sha256sum "$mode/mcpguard") >> "$d/binaries.sha256"
    step "$mode-tests" ctest --test-dir "$work/$mode" --output-on-failure --no-tests=error -j1
done
step install cmake --install "$work/Release"
bin="$work/installed/bin/mcpguard"
step installation python3 -B tests/integration/s11_installed_workflow.py "$bin"
step web python3 -B tests/integration/u8_web.py "$bin" "$root/results/l6-control-web-20261213/dist"
cache=$HOME/.cache/mcpguard
step legacy "$cache/u2-sdk/bin/python" -B tests/integration/u2_sdk_probe.py --gateway "$bin"
for spec in s9_downstream_pagination p7_subscriptions p3_mrtr_registry; do
    step "$spec" "$cache/v21-official-sdk-20261204/bin/python" -B "tests/integration/$spec.py" "$bin" --sdk
done
step smoke python3 -B tests/integration/l1_capacity.py "$bin" --rates 10 --mix fast slow stream catalog cancel --full --collector intermittent --telemetry boundary --spool-export async --wire-groups 4 --wire-policy critical-single --policies branch-refresh --checkpoint-offers 3 --require-complete --output "$work/installed-smoke"
step inventory python3 -B tools/dependency_inventory.py "$bin" "$d" --research
step spdx python3 -m jsonschema -i "$d/mcpguard.spdx.json" "$root/results/v23-s11-sbom-20261212/official-spdx-2.3-schema.json"
step source-check sha256sum -c "$d/source.sha256"
(cd "$work"; sha256sum installed/bin/mcpguard >> "$d/binaries.sha256"; sha256sum -c "$d/binaries.sha256")
cp -r "$work/installed-smoke" "$d/"
date --iso-8601=seconds > "$d/finished.txt"
