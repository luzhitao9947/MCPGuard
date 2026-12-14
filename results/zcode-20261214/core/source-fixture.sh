set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/live-core-20261214" MCPGUARD_TEST_STARTUP_SECONDS=30 PYTHONDONTWRITEBYTECODE=1
d=$PWD/results/zcode-20261214/core
trap 'echo $? > "$d/source-fixture.exit"' EXIT
cmake --build "$BUILD_DIR" --target approval_test_gate -j2
sha256sum -c "$d/final-sources.sha256" --quiet
sha256sum "$BUILD_DIR/mcpguard"
ctest --test-dir "$BUILD_DIR" --no-tests=error --output-on-failure -R '^s6\.operation_fence$'
