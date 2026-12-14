set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/live-core-20261214" MCPGUARD_TEST_STARTUP_SECONDS=30 PYTHONDONTWRITEBYTECODE=1
d=$PWD/results/zcode-20261214/core
trap 'echo $? > "$d/recheck.exit"' EXIT
export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
for b in "$BUILD_DIR" "$BUILD_DIR-asan"; do
 sha256sum "$b/mcpguard"
 cmake --build "$b" --target mcpguard -j2
 sha256sum "$b/mcpguard"
 ctest --test-dir "$b" --no-tests=error --output-on-failure -R '^live\.calls$'
done
sha256sum CMakeLists.txt include/*.h src/main.c src/*/*.[ch] tests/integration/live_calls.py > "$d/sources.sha256"
sha256sum -c "$d/sources.sha256" --quiet
