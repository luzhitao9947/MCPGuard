# L4.6 独立流式与排队保留样本

试验前固定 `preregistered.json`、O7 及规则文件的 SHA-256，见 [预声明摘要](commitment.json)。每个构建的两档使用同一组随机请求 ID 及同一测试块顺序。两个构建使用不同的预声明种子。每档只测 7 次本机投放，采集端接收全部跨度。工具服务地址与客户端均为回环。只有队列测试块出现同时活动的三个请求，分别为一条受控持有请求、一条排队请求和一条被拒绝请求。未进行吞吐或容量施压。

冻结 O7 以独立进程从冻结源码目录运行。输入仅为打乱顺序的 OTLP 组，路径是独立的随机文件名。预期标签、服务端事件、客户端结果及本机审计不传给 O7。运行后按随机 Trace ID 核对结果。审计只用于复核跨度到达与独立预期。测试资产以及失败的尝试均独立放在本批次目录。

| 实际情况 | 原始 O7，E+ | 原始 O7，G |
|---|---|---|
| SSE 在进度后正常结束 HTTP 传输，缺少 MCP 最终结果 | 弃答 | 弃答 |
| SSE 已声明 HTTP 内容长度，提前关闭 | response_interrupted | response_interrupted |
| 客户端收到首个进度后断开，服务端收到连接结束 | 弃答 | 弃答 |
| 正常慢速 SSE，三条进度和算术结果 42 | 健康 | 健康 |
| 持有后成功完成的请求 | 健康 | 健康 |
| 进入队列、释放后成功完成的请求 | 健康 | 健康 |
| 满队列拒绝，HTTP 503 且没有上游业务派发 | 弃答 | 弃答 |

两档在 Release 和 Debug 中均精确 4/7（含 3 条正常和 1 条故障），弃答 3/7。两个方向都没有误报。根因不明确的三条样本不能计作已正确定位。每次 E+ 共发送 14,635 字节 OTLP 请求体，G 共 11,757 字节。这个小样本仅支持记录该组实际差异，使用它调规则会使这一批失去独立保留性质。

最初在常规文件系统上启动的两次首档采集未在 4 秒时限内完成，第二次记录到生产队列仍有 11 个跨度、0 个采集批次。未对未完成试验评分，完整试验将临时库和运行中的输出移至 WSL 内存文件系统后执行，仍采用预声明的相同输入、判定和 O7 代码。磁盘耐久性与实际磁盘成本不在本次 tmpfs 验收范围内。[初次日志](Release.log) · [第二次未排空](../l4-stream-gaps-Release-20261213-r2/diagnostic-upload/terminal-unsettled.json)

复核入口位于仓库根目录。使用新的空路径保存每个独立数据集，运行结束再将结果复制到持久化目录。

```bash
src=$(cat results/l4-upload-build-20261213/source.txt)
out=$PWD/results/l4-stream-gaps-design-20261213
trial=$(mktemp -d /dev/shm/l4-stream-XXXXXX)
export TMPDIR=/dev/shm PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
nice -n 19 python3 tests/integration/l4_stream_gaps.py "$src/Release/mcpguard" "$out" "$trial/Release"
nice -n 19 python3 tests/integration/l4_stream_gaps.py "$src/Debug/mcpguard" "$out" "$trial/Debug"
```
