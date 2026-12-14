#!/usr/bin/env bash
set -euo pipefail
. /etc/os-release
if [[ "$ID" != ubuntu ]]; then
    printf 'This dependency installer targets Ubuntu.\n' >&2
    exit 1
fi
packages=(build-essential cmake gdb git curl openssl pkg-config python3 libevent-dev
          libcurl4-openssl-dev libjson-c-dev libssl-dev libpcre2-dev libicu-dev libsqlite3-dev valgrind)
if (( EUID == 0 )); then
    apt-get update
    apt-get install -y --no-install-recommends "${packages[@]}"
else
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends "${packages[@]}"
fi
printf '%s\n' '网关依赖已安装。网页演示另需 WSL 版 Node 和 npm。请执行 make web-check，首次使用再执行 npm --prefix web-admin ci。见 docs/course-environment.md。'
