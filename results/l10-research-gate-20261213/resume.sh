#!/usr/bin/env bash
set -euo pipefail
d=$(cd "$(dirname "$0")" && pwd)
root=${d%/results/*}
cd "$d"
mkdir resume-claimed
exec > resume-process.log 2>&1
trap 'code=$?; printf "%s\n" "$code" > "$d/resume-exit.txt"' EXIT
date --iso-8601=seconds > resume-start.txt
printf '%s\n' "$$" > resume-pid.txt
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
work=$(cat "$d/stage.txt")
freeze=$(cat "$root/results/v23-s11-cancel-freeze-20261212/source.txt")
exec 9>"$freeze/.supervisor-s11-saturation.lock"
flock -n 9 || exit 75
[[ $(cat "$d/exit.txt") == 8 && $(grep -c '\*\*\*Failed' "$d/Release-tests.log") == 1 ]]
grep -q 'p5.upstream_bearer .*\*\*\*Failed' "$d/Release-tests.log"
(cd "$work"; sha256sum -c "$d/binaries.sha256")
cd "$work/source"
sha256sum -c "$d/source.sha256" > "$d/resume-source-check.log"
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
step Release-bearer-ctest ctest --test-dir "$work/Release" --output-on-failure --no-tests=error -R '^p5[.]upstream_bearer$'
mode=Debug
step Debug-configure cmake -S . -B "$work/Debug" -DCMAKE_BUILD_TYPE=Debug -DMCPGUARD_SANITIZE=ON -DCMAKE_INSTALL_PREFIX="$work/installed"
step Debug-build cmake --build "$work/Debug" -j2
(cd "$work"; sha256sum Debug/mcpguard) >> "$d/binaries.sha256"
step Debug-tests ctest --test-dir "$work/Debug" --output-on-failure --no-tests=error -j1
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
