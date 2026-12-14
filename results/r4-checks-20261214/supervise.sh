#!/usr/bin/env bash
set -euo pipefail
root=$(realpath "$1")
cd "$root/source"
export PYTHONDONTWRITEBYTECODE=1 TMPDIR="$root"
test ! -e "$root/formal"
run="$root/supervision"
mkdir "$run"
exec 9>"$run/owner.lock"
flock -n 9
record_exit() {
    code=$?
    date -u --iso-8601=seconds > "$run/end.txt"
    printf '%s\n' "$code" > "$run/exit.txt"
}
trap record_exit EXIT
echo $$ > "$run/pid.txt"
cat /proc/sys/kernel/random/boot_id > "$run/boot-id.txt"
date -u --iso-8601=seconds > "$run/start.txt"
sha256sum --check "$root/first.sha256" > "$run/input-check.txt"
timeout 1400s nice -n 10 python3 -B -u -m tools.r4_paired "$root/mcpguard" "$root/formal" > "$run/driver.log" 2>&1 &
child=$!
echo "$child" > "$run/driver-pid.txt"
wait "$child"
date -u --iso-8601=seconds > "$run/measurement-end.txt"
python3 -B -m tools.r4_summary "$root/formal" > "$run/totals.json"
sha256sum "$root/formal/manifest.json" "$root/formal/primary.json" "$run/totals.json" > "$run/output.sha256"
