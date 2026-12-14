# U0 回归基线

## 源码和结果身份

真实工作树为 E:\Ecode\MCPGuard。没有 Git 元数据。以已验证的 MCPGuard-ChatGPT-Handoff-20261124.zip 中 project/ 为比对基准，工作树源码、文档和历史结果共 67 个文件逐字节一致。冻结包、SHA256SUMS 和差异记录见 [U0 源码证据](../results/u0-source-20261124T022108Z)。M1–M7 原进度保留。

## 实际运行

在 WSL2 Ubuntu 24.04 执行 bash deploy/check-env.sh，随后串行执行 make test、make asan、make demo、make experiments。BUILD_DIR 为 /home/lzt/.cache/mcpguard/u0-baseline-20261124T022100Z/build，实验使用新的 results/u0-baseline-20261124T022100Z。原始命令输出位于同一个 WSL 证据目录。

| 验证 | 结果 |
|---|---|
| 依赖和回环环境 | 通过 |
| 普通 CTest | 9 通过，0 失败，0 未运行 |
| ASan/LSan/UBSan CTest | 9 通过，0 失败，0 未运行 |
| make demo | 通过 |
| 完整实验 | 222 行安全、99 行故障、44 行性能 |

本次实验覆盖现代 MCP 子集。历史无原因标签的 503 仅提供状态码证据。源码存在全局 32 槽准入、libcurl 64 连接预算、上游响应及实验性 HTTP 故障等不同边界。U1 必须从实际带原因的响应及计数差分建立归因。
