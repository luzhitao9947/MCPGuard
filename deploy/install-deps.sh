#!/usr/bin/env bash
set -euo pipefail
. /etc/os-release
if [[ "$ID" != ubuntu ]]; then
    printf 'This dependency installer targets Ubuntu.\n' >&2
    exit 1
fi
packages=(build-essential cmake gdb git curl pkg-config python3 libevent-dev
          libcurl4-openssl-dev libjson-c-dev libssl-dev libpcre2-dev libicu-dev libsqlite3-dev valgrind)
if (( EUID == 0 )); then
    apt-get update
    apt-get install -y --no-install-recommends "${packages[@]}"
else
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends "${packages[@]}"
fi
