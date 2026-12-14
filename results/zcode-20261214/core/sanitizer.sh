set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/live-core-20261214" MCPGUARD_TEST_STARTUP_SECONDS=30 PYTHONDONTWRITEBYTECODE=1
d=$PWD/results/zcode-20261214/core
trap 'echo $? > "$d/sanitizer.exit"' EXIT
export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
export BUILD_DIR="$BUILD_DIR-asan"
cmake -S . -B "$BUILD_DIR" -DCMAKE_BUILD_TYPE=Debug -DMCPGUARD_SANITIZE=ON
cmake --build "$BUILD_DIR" -j3 --target mcpguard
sha256sum "$BUILD_DIR/mcpguard"
python3 -B tests/integration/live_calls.py "$BUILD_DIR/mcpguard" > "$d/asan.json"
ctest --test-dir "$BUILD_DIR" --output-on-failure --no-tests=error -R '^(s5\.lifecycle_loopback|u2\.interop|m5\.integration|u8\.approval)$' -j1
