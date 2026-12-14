#!/usr/bin/env bash
set -euo pipefail
. /etc/os-release
printf '%s\n' "$PRETTY_NAME"
uname -r
for tool in gcc cmake make gdb git curl pkg-config valgrind python3; do
    command -v "$tool"
done
for library in libevent libcurl json-c openssl libpcre2-8 icu-uc sqlite3; do
    printf '%s %s\n' "$library" "$(pkg-config --modversion "$library")"
done
pkg-config --atleast-version=7.85 libcurl
python3 - <<'PY'
import socket
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    print("Loopback listener:", listener.getsockname())
PY
