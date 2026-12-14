#!/usr/bin/env bash
set -euo pipefail
d=$(cd "$(dirname "$0")" && pwd)
base=${d%/*}
cd "$d"
mkdir claimed
exec > process.log 2>&1
trap 'code=$?; printf "%s\n" "$code" > exit.txt' EXIT
date --iso-8601=seconds > queued.txt
cat /proc/sys/kernel/random/boot_id > boot-id.txt
printf '%s\n' "$$" > linux-pid.txt
sha256sum -c inputs.sha256
prior="$base/l0-final-supervisor-20261213"
echo WAITING_FOR_FINAL_GATE
pid=$(cat "$prior/linux-pid.txt")
while [[ ! -f "$prior/exit.txt" ]]; do
    if [[ $(cat "$prior/boot-id.txt") != $(cat boot-id.txt) || ! -r "/proc/$pid/cmdline" ]] ||
       ! grep -Fq "$prior/run.sh" "/proc/$pid/cmdline"; then
        echo "Preceding process no longer verified"
        exit 65
    fi
    sleep 45
done
for prior in "$base/v23-s11-cancel-8h-supervisor-20261213/supervisor-exit.txt" "$base/l1-paired-supervisor-20261213/exit.txt"; do
    [[ -f "$prior" && $(cat "$prior") == 0 ]] || exit 65
done
freeze=$(cat "$base/v23-s11-cancel-freeze-20261212/source.txt")
exec 9>"$freeze/.supervisor-s11-saturation.lock"
flock -n 9 || exit 75
work=$(cat source.txt)
out="$base/l3-paired-delivery-20261213"
test ! -e "$out" && test ! -e "$work/evidence" || exit 75
cd "$work"
sha256sum -c "$d/frozen.sha256" > "$d/inputs-verified.log"
test "$(df -Pk . | awk 'NR==2{print $4}')" -gt 1048576 || exit 73
date --iso-8601=seconds > "$d/start.txt"
export PYTHONDONTWRITEBYTECODE=1
code=0
timeout --signal=INT --kill-after=15s 2700s python3 -B tools/l3_paired.py maintenance-control research evidence > "$d/windows.log" 2>&1 || code=$?
printf '%s\n' "$code" > "$d/experiment-exit.txt"
if [[ -d evidence ]]; then
    mkdir "$out"
    cp -r evidence/. "$out/"
fi
if (( code )); then exit "$code"; fi
python3 -B - "$out" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
manifest = json.loads((root / "manifest.json").read_bytes())
if manifest["smoke"] or len(json.loads((root / "design.json").read_bytes())["schedule"]) != 12:
    raise ValueError("Incomplete delivery comparison")
for path, expected in manifest["sha256"].items():
    if hashlib.sha256((root / path).read_bytes()).hexdigest() != expected:
        raise ValueError(path)
print(json.loads((root / "primary.json").read_bytes()))
PY
date --iso-8601=seconds > "$d/finished.txt"
