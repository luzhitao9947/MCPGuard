set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/course-20261214-build" PYTHONDONTWRITEBYTECODE=1 PATH="$HOME/node22/bin:$PATH"
d="$PWD/results/course-20261214/job-test2"
trap 'echo $? > "$d/exit.txt"' EXIT
export MCPGUARD_TEST_STARTUP_SECONDS=30; python3 -B -u tests/integration/course_jobs.py "$BUILD_DIR/mcpguard"
ctest --test-dir "$BUILD_DIR" -R '^u8\.experiments$' --output-on-failure
