#!/usr/bin/env bash
set -euo pipefail

supervisor=$(cd "$(dirname "$0")" && pwd)
base=${supervisor%/*}
prior="$base/v23-s11-cancel-8h-supervisor-20261213"
trial="$base/l1-paired-capacity-20261213"
mkdir "$supervisor/claimed"
exec > "$supervisor/run.log" 2>&1
trap 'code=$?; printf "%s\n" "$code" > "$supervisor/exit.txt"' EXIT
date --iso-8601=seconds > "$supervisor/queued.txt"
printf '%s\n' "$$" > "$supervisor/linux-pid.txt"
cat /proc/sys/kernel/random/boot_id > "$supervisor/boot-id.txt"
echo WAITING_FOR_EIGHT_HOUR_VERIFICATION

# Sleep without holding the long-workload lock until the preceding verifier terminates.
previous_pid=$(cat "$prior/linux-pid.txt")
while [[ ! -f "$prior/supervisor-exit.txt" ]]; do
    if ! test -r "/proc/$previous_pid/cmdline" || ! grep -Fq "$prior/run.sh" "/proc/$previous_pid/cmdline"; then
        echo "Prerequisite supervisor has no exit evidence"
        exit 65
    fi
    sleep 45
done
for stage in supervisor experiment s11_acceptance s11_timeline; do
    [[ $(cat "$prior/$stage-exit.txt") == 0 ]] || exit 65
done
test -s "$prior/s11_acceptance.json" && test -s "$prior/s11_timeline.json" || exit 65
freeze=$(cat "$base/v23-s11-cancel-freeze-20261212/source.txt")
exec 9>"$freeze/.supervisor-s11-saturation.lock"
flock -n 9 || exit 75
test ! -e "$trial"
cd "$(cat "$supervisor/source.txt")"
sha256sum -c "$supervisor/frozen.sha256" > "$supervisor/verified-inputs.log"
date --iso-8601=seconds > "$supervisor/start.txt"
timeout --signal=INT --kill-after=10s 1500s python3 -B tools/l1_paired.py Release/mcpguard "$trial"
test -s "$trial/primary.json" && test -s "$trial/manifest.json"
date --iso-8601=seconds > "$supervisor/finished.txt"
