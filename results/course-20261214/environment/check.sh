#!/usr/bin/env bash
# Run from the repository root. Test a disposable copy, never the active console.
set -euo pipefail
export npm_config_audit=false npm_config_fund=false
base=cb63c3ef919958a5c23c7a41351daf8365346221
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
git -c safe.directory="$PWD" archive "$base" web-admin | tar -C "$tmp" -xf -
cp web-admin/{package.json,check-env.mjs} "$tmp/web-admin"
cp Makefile "$tmp"
bash -n deploy/install-deps.sh
cd "$tmp"
echo "Original UI fixture $base plus this round's package scripts, runtime check and Makefile"
sha256sum Makefile web-admin/{package.json,package-lock.json,check-env.mjs}
make web-check
expect_failure() {
    local name=$1 reason=$2
    shift 2
    echo "---- $name"
    if "$@" > "$name.log" 2>&1; then echo "unexpected success"; exit 1; fi
    cat "$name.log"
    grep -Fq "$reason" "$name.log"
}
mkdir no-node no-npm old-npm
ln -s "$(command -v node)" no-npm/node
ln -s "$(command -v npm)" no-node/npm
printf '#!/bin/sh\necho 6.14.18\n' > old-npm/npm
chmod +x old-npm/npm
expect_failure missing-node 'make web-check' env PATH="$tmp/no-node" /usr/bin/make web-check
expect_failure missing-npm 'make web-check' env PATH="$tmp/no-npm" /usr/bin/make web-check
expect_failure npm6-stub '版本 3 锁文件' env PATH="$tmp/old-npm:$PATH" make web-check
expect_failure no-ts '不能直接导入' env NODE_OPTIONS=--no-experimental-strip-types make web-check
expect_failure missing-deps 'npm --prefix web-admin ci' make web-build
echo "---- npm ci, test, build in isolated web-admin"
npm --prefix web-admin ci
npm --prefix web-admin test
npm --prefix web-admin run build
for path in dist/index.html dist/assets/main.js dist/assets/main.css; do test -s "web-admin/$path"; done
sed -i 's|<title>|<title>rebuilt |' web-admin/index.html
make web-build
grep -q '<title>rebuilt ' web-admin/dist/index.html
echo 'Updated markup reached dist despite existing bundle.'
echo 'const deliberatelyInvalid: number = "x";' > web-admin/src/invalid.ts
expect_failure broken-demo 'TS2322' make demo-v2
expect_failure broken-check 'TS2322' make demo-v2-check
if grep -F 'tools.demo_v2' broken-*.log; then exit 1; fi
sha256sum web-admin/package-lock.json
echo 'Verified preflight failures, current assets and no gateway launch on build error.'
