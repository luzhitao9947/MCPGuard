set -euo pipefail
cd /mnt/e/Ecode/MCPGuard-GitHub
umask 077
export BUILD_DIR="$HOME/.cache/mcpguard/course-20261214-build" PYTHONDONTWRITEBYTECODE=1 PATH="$HOME/node22/bin:$PATH"
d="$PWD/results/course-20261214/sessions"
trap 'echo $? > "$d/exit.txt"' EXIT
python3 -B results/course-20261214/check_sessions.py > "$d/linked.json"; echo "Both session audits, stored results, trace membership, asset hashes and credential cleanup verified"
