# L8.1 HTTP/2 取消与同连接并行请求

2026-12-13，Ubuntu 24.04 / WSL2。受控回环 HTTPS 只协商 `h2`，使用临时本机 CA、完整认证、两个独立租户、只读工具及逐请求指纹预检。客户端通过关闭下游 SSE 响应取消请求。网关使用 libcurl 的 multi 会话，测试对端直接观察流编号、帧事件及连接关闭。原始顺序来自测试服务的同一单调时钟。[MCP 2026-07-28 取消语义](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation) · [libcurl 的并发复用](https://curl.se/libcurl/c/CURLMOPT_PIPELINING.html) · [撤销传输句柄](https://curl.se/libcurl/c/curl_multi_remove_handle.html)

## 实测

首次探索把另一条流的响应门槛设为收到取消重置。前 1.5 秒内未收到，随后测试收尾结束了连接。保留这次原始失败及当时的测试代码。第二个场景改为让另一条流按独立的 350 ms 定时器结束，在此期间持续接收 HTTP/2 帧。取第一个进度事件后关闭发起方的 HTTP 连接，在约 150 ms 时采样网关资源。两种载荷各自独立，第二个场景无需等待任何控制帧就可发出另一条流的正常终态。[初次记录](../l8-h2-transport-Release-20261213/peer.json) · [初次日志](Release.log)

| 证据 | Release | Debug，ASan/UBSan |
|---|---:|---:|
| TLS 连接数 | 1 | 1 |
| 取消前 / 首次取消后采样 / 最终活跃上游数 | 2 / 1 / 0 | 2 / 1 / 0 |
| 取消前 / 首次取消后采样 / 最终请求上下文 | 2 / 1 / 0 | 2 / 1 / 0 |
| 客户端关闭至另一条流完成事件，ms | 351.208 | 350.704 |
| 客户端关闭至服务端观察到重置，ms | 351.446 | 351.166 |
| 另一条流完成事件至观察到重置，ms | 0.237 | 0.461 |
| 预热后 / 排空后进程 FD 数 | 14 / 14 | 14 / 14 |

两个构建均在同一 TLS 连接上接收业务流 5 和 9。下游取消流 5，流 9 成功返回对应请求的数据，流 13 继续复用连接并完成。网关 Trace 与上游请求用父子跨度和 Trace ID 关联。结束时十余项资源指标归零，包括应用缓冲、上游活动传输及请求上下文。服务端最终只观察到流 5 被重置，实际错误码 5，即 `STREAM_CLOSED`。150 ms 的本地观察窗口中均未收到该重置；该窗口仅用来区分独立流完成之前与之后的行为。上游是否在该时刻停止外部工作不属于当前证据。[Release 原始事件](../l8-h2-transport-Release-20261213-r2/peer.json) · [Debug 原始事件](../l8-h2-transport-Debug-20261213-r2/peer.json) · [RFC 9113 的流重置](https://www.rfc-editor.org/rfc/rfc9113.html#section-6.4) · [错误码](https://www.rfc-editor.org/rfc/rfc9113.html#section-7)

本机链接包为 `libcurl4t64 8.5.0-2ubuntu10.16` 和 `libnghttp2-14 1.59.0-1ubuntu0.5`。上游 curl 8.5.0 的 `http2_data_done` 在处理中断时提交 `NGHTTP2_STREAM_CLOSED` 并触发 nghttp2 会话发送。curl 当前开发分支的相应流程还显式刷新下层输出缓冲。观测顺序与缓冲延迟的假设一致，Ubuntu 补丁差异和连接事件调度仍需独立排查。并行流隔离、连接复用、网关资源回收均已实测。取消重置在未等待其他网络活动时及时到达的假设未得到支持。[本机链接版本](linked-versions.txt) · [curl 8.5.0 来源](https://github.com/curl/curl/blob/curl-8_5_0/lib/http2.c#L252) · [curl 开发分支](https://github.com/curl/curl/blob/master/lib/http2.c#L410)

## 复核

以下命令在仓库根目录执行，使用已有隔离虚拟环境中的 `h2==4.3.0`。两种构建各有独立输出目录。首次试验的脚本副本位于 `initial-held.py`。后续试验可使用 `--require-early-reset` 在确认同连接且兄弟流仍在活动时检查及早重置。

```bash
src=$(cat results/l1-slots-build-20261213/source.txt)
venv=$(cat results/v23-s9-http2-build-20261212/venv.txt)
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
nice -n 19 ionice -c3 "$venv/bin/python" tests/integration/l8_http2_cancellation.py "$src/Release/mcpguard" "$release_output"
nice -n 19 ionice -c3 "$venv/bin/python" tests/integration/l8_http2_cancellation.py "$src/Debug/mcpguard" "$debug_output"
```
