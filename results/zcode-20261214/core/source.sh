set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/live-core-20261214" MCPGUARD_TEST_STARTUP_SECONDS=30 PYTHONDONTWRITEBYTECODE=1
d=$PWD/results/zcode-20261214/core
trap 'echo $? > "$d/source.exit"' EXIT
export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
sha256sum CMakeLists.txt include/*.h src/main.c src/*/*.[ch] tests/integration/live_calls.py > "$d/final-sources.sha256"
for variant in debug asan; do
 b=$BUILD_DIR
 if [ "$variant" = asan ]; then b="$BUILD_DIR-asan"; fi
 cmake --build "$b" --target mcpguard -j3
 sha256sum "$b/mcpguard"
 python3 -B tests/integration/live_calls.py "$b/mcpguard" > "$d/source-$variant.json"
 sha256sum -c "$d/final-sources.sha256" --quiet
done
ctest --test-dir "$BUILD_DIR" --no-tests=error --output-on-failure -R '^(s6\.operation_fence|p3\.mrtr_registry|u3\.revocation|p5\.upstream_bearer|u8\.approval)$' -j1
