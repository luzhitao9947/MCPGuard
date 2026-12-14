#!/usr/bin/env bash
set -euo pipefail
umask 077
d=$(cd "$(dirname "$0")" && pwd)
cd "$d/../.."
mkdir "$d/claimed"
exec >"$d/launcher.log" 2>&1
trap 'rc=$?; echo "$rc" > "$d/exit.txt"' EXIT
echo $$ > "$d/pid.txt"
grep -q '"state":"interrupted"' results/r9-formal-20261214/exit.json
bash tools/r10_gate.sh results/r10-gate-20261214 "$(cat results/r4-build-20261214/source.txt)" results/r4-build-20261214/source.sha256 results/r9-probes-20261214/supervision2/capture results/r10-web-20261214 ../MCPGuard/results/v23-s11-sbom-20261212/official-spdx-2.3-schema.json
python3 -B -m tools.r10_check results/r10-gate-20261214 results/r10-web-20261214 > "$d/checks.json"
