set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/live-core-20261214" MCPGUARD_TEST_STARTUP_SECONDS=30 PYTHONDONTWRITEBYTECODE=1
d=$PWD/results/zcode-20261214/core
trap 'echo $? > "$d/debug.exit"' EXIT
cmake -S . -B "$BUILD_DIR" -DCMAKE_BUILD_TYPE=Debug
cmake --build "$BUILD_DIR" -j3 --target mcpguard
sha256sum "$BUILD_DIR/mcpguard"
python3 -B tests/integration/live_calls.py "$BUILD_DIR/mcpguard" > "$d/debug.json"
ctest --test-dir "$BUILD_DIR" --output-on-failure --no-tests=error -R '^(u2\.interop|u3\.admin|u4\.pin_history|u4\.secure_stream|u8\.approval|u8\.web|m5\.integration|s5\.lifecycle_loopback)$' -j1
