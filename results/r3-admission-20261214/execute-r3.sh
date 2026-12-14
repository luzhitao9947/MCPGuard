set -euo pipefail
repo=/mnt/e/Ecode/MCPGuard-GitHub
proof=$repo/results/r3-admission-20261214
results=$repo/results/r3-triplets-20261214
mkdir run
exec 9>"$HOME/.cache/mcpguard/.r3-paired.lock"
flock -n 9
trap 'rc=$?; echo "$rc" > run/exit.txt; cp run/*.txt run/*.log "$proof" 2>/dev/null || true; echo "R3 terminal $rc"; exit "$rc"' EXIT
cp "$repo/tests/integration/r3_admission.py" run/r3_admission.py
chmod a-w run/r3_admission.py
diff -u --label frozen/r3_admission.py --label revised/r3_admission.py tests/integration/r3_admission.py run/r3_admission.py > run/fixture-change.txt || test $? = 1
sha256sum -c --quiet source.sha256
sha256sum -c frozen.sha256
sha256sum run/r3_admission.py tools/r3_paired.py docs/r3-admission.md > run/validation.sha256.txt
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
for profile in Release Debug; do
  PYTHONPATH="$PWD/tests/integration" timeout 70 python3 -B run/r3_admission.py "$profile/mcpguard" --output "run/$profile-controls" > "run/$profile-controls.log" 2>&1 || { tail -n 20 "run/$profile-controls.log"; exit 1; }
  cp -r "run/$profile-controls" "$proof"
  echo "$profile controls verified"
done
binary_digest=2da4b7a44b083a9d15c2ce110cfc2eac537e4e502634f0bc09a300f934d8335c
timeout 60 python3 -B tools/r3_paired.py smoke run/smoke Release/mcpguard "$binary_digest" > run/smoke.log 2>&1
python3 -B tools/r3_paired.py verify run/smoke
cp -r run/smoke "$proof"
sha256sum -c --quiet source.sha256
sha256sum -c frozen.sha256
test ! -e "$results"
test ! -e run/paired
date --iso-8601=seconds > run/start.txt
echo "$$" > run/supervisor.txt
cp run/*.txt run/*.log "$proof"
timeout 600 python3 -B tools/r3_paired.py measure run/paired Release/mcpguard "$binary_digest" > run/measure.log 2>&1
date --iso-8601=seconds > run/end.txt
sha256sum -c --quiet source.sha256
sha256sum -c frozen.sha256
python3 -B tools/r3_paired.py verify run/paired > run/verify.txt
cp -r run/paired "$results"
python3 -B tools/r3_paired.py verify "$results" | cut -c1-250
