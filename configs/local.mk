# 使用 make -f Makefile -f configs/local.mk run 加载此样例。
# 网关绑定 127.0.0.1，启动两个样例上游后再启动网关。
PORT = 8787
UPSTREAM_PORT = 8788
OPERATIONS_PORT = 8789
# 从 WSL 中指定 BUILD_DIR，可将构建文件放在 Linux ext4。
BUILD_DIR = $(HOME)/.cache/mcpguard/build
