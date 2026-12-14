set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/course-20261214-build" PYTHONDONTWRITEBYTECODE=1 PATH="$HOME/node22/bin:$PATH"
d="$PWD/results/course-20261214/verified"
trap 'echo $? > "$d/exit.txt"' EXIT
node -v; npm --version; sha256sum web-admin/package-lock.json
npm --prefix web-admin test
npm --prefix web-admin run build
export MCPGUARD_TEST_STARTUP_SECONDS=30
make demo-v2-check
sha256sum "$BUILD_DIR/mcpguard" web-admin/package-lock.json web-admin/dist/{index.html,assets/main.js,assets/main.css}
python3 -B tests/integration/u8_web.py "$BUILD_DIR/mcpguard" web-admin/dist
