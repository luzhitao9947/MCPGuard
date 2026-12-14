# 课程答辩速查 · 一次点击经过哪些进程

**MCPGuard 是智能体调用已登记工具的统一入口。** 以本机诊断为例，客户端只需要认识网关公开的工具名。网关负责核验身份、选择上游和检查工具定义。管理员能看到调用经过哪些环节，也可以用预置规则演练失败和恢复。

## 四个现象怎么解释

| 现象 | 请求路径和处理 | 现场证据 |
|---|---|---|
| 正常诊断 | 浏览器提交 `workflow` 任务。Python 工作进程启动独立的 C 子网关和诊断夹具。确定性客户端并发请求日志和指标，等两步结束再探测 TCP | 日志来自受控文件。指标服务用 HTTP 读取**子网关**的 `/metrics`。探测服务实际连接预先登记的回环端口，夹具执行 `accept()`。看任务编号、各步尝试、`tcp_status` 及任务 Trace |
| 工具定义变化 | 管理员提交 `course` 任务，服务端探测程序经**当前主网关**调用 `catalog__inspect`。定义从稳定版切换到预置 schema 版后，网关在派发业务调用前核验目录指纹 | 比较本轮读取的 `label.maxLength` 和已批、待批摘要。参数 `demo` 只有 4 个字符，在 32 和 8 两个上限内均合法。预期 403 的关键证据是 `definition_quarantined` |
| 人工审批 | 管理员核对差异并提交当前待批摘要。数据库更新条件同时匹配工具、端口和待批摘要，旧摘要不能批准新变化。确认本次操作已应用后再探测 | 预期 200，核对 `structuredContent.variant` 从 `stable` 变为 `schema`，新批准摘要等于上一步待批摘要 |
| 故障与恢复 | 管理员发布预置配置。相同工具和请求标识命中 `pre_request` 规则，网关直接返回 503。管理员停止注入后再探测 | 核对本次控制票号、`course-fault` 规则命中及故障跨度。恢复时核对 200 和 `schema` 业务结果。该 503 来自网关，不能据此判断工具服务已宕机 |

[演示启动器](../tools/demo_v2.py)在主网关上做启动检查，运行概览可能已有计数。页面新提交的诊断任务自带独立结果。[固定探测程序](../tools/course_probe.py)直接向目录夹具读取定义快照，实际工具调用仍经过主网关。五次探测复用请求标识 `course-fault` 以匹配规则，每次分配独立的 `trace_id`。查看调用关系时按 [Trace 生成逻辑](../tools/trace_report.py#L50)核对同一 Trace 中的父子跨度，跨步依赖另看链接。单次耗时、平均值和分位数含义不同。

**为什么点击后不能马上说“已生效”？** HTTP 202 表示已受理。按照[控制回执](../web-admin/src/controlReceipt.ts)，提交后新发起的轮询须处于同一 `control_epoch`，完成票号与本次 `ticket` 一致且结果为 `published`。审计里的 `sqlite_commit` 只证明数据库已提交。实验任务还要等任务终态，再核对真实返回内容。历史归档只说明当时的结果。

## 网络编程与线程在哪里

主网络路径由 libevent Reactor 驱动。一个上游暂时没有数据时，事件循环可以处理其他就绪连接。网络回调负责推进请求状态，耗时的数据库和实验工作通过有界队列或独立进程处理。并发连接数不对应 C 工作线程数。

| 功能 | 直接使用的函数或机制 | 源码 | 答辩时可以这样说 |
|---|---|---|---|
| 数据面监听 | `evhttp_bind_socket_with_handle`、`getsockname`、`evhttp_set_gencb`、`event_base_dispatch` | [main.c](../src/main.c#L451) | 网关让 libevent 监听本机端口，读取实际端口号，请求到来时回调 `serve` |
| 上游并发 | `curl_multi_add_handle`、`watch_socket`、`watch_timer`、`curl_multi_socket_action`、`curl_multi_info_read` | [upstream.c](../src/net/upstream.c#L273) | libcurl 告知要等哪些读写事件和定时器，libevent 就绪后再推进传输、收取完成消息 |
| 排队断连与流式响应 | `recv` 配合 `MSG_PEEK` 和 `MSG_DONTWAIT`、`stream_ready`、`evhttp_send_reply_chunk_with_cb` | [proxy.c](../src/net/proxy.c#L509) | 排队期间非阻塞探查对端关闭，发送 SSE 时根据下游缓冲情况控制读取 |
| 安全预检 | `check_call_catalog`、`approval_submit`、`observe`、`apply_approval` | [预检](../src/net/proxy.c#L1879) · [工作线程](../src/security/approval_worker.c#L57) · [批准条件](../src/security/baseline.c#L196) | 完整安全模式先检查工具定义，后台线程处理指纹和操作账本，人工审批要匹配当前待批值 |
| 管理控制 | `evhttp_bind_socket`、`socketpair`、`pthread_create`、`send_job`、`work`、`publish_result` | [reload.c](../src/routing/reload.c#L393) | 同一事件循环服务独立管理端口，通过进程内 Unix 套接字把任务交给控制线程，结果回到事件循环后应用 |
| 实验任务 | `posix_spawn`、`admin_experiments_poll`、`waitpid` 配合 `WNOHANG` | [admin_experiments.c](../src/routing/admin_experiments.c#L218) · [Python 监督器](../tools/admin_experiment.py) | 控制线程按白名单启动独立进程组，最多一个运行、一个排队，按时限回收 |
| 遥测 | `worker`、`export_worker` | [sink.c](../src/trace/sink.c#L617) | 启用审计或导出时，工作线程消费有界队列。启用持久化和异步发送时可再用一个导出线程 |
| Python 诊断及夹具 | `ThreadPoolExecutor(max_workers=2)`、`ThreadingHTTPServer`、`socket.create_connection` | [工作流](../agents/diagnosis_workflow.py#L99) · [工具服务](../servers/network_diagnostics.py#L23) · [实验监听器](../tests/integration/u7_diagnosis_workflow.py#L44) | 工作进程里的两个客户端线程并发获取日志和指标，夹具线程响应请求，探测服务发起真实 TCP 连接 |

**哪些 socket 操作是项目自己写的？** C 网关的常规 HTTP 监听交给 libevent，常规上游连接交给 libcurl。C 代码直接调用了表中的 `getsockname`、`recv`，以及线程通信的 `socketpair`、`send` 和 `recv`。[连接故障回调](../src/net/upstream.c#L581)还有一处直接调用 `socket()` 的分支。可以现场指给老师看的完整 `socket → bind → listen → accept` 序列位于 Python 诊断夹具的 `scenario()`，对应本机 TCP 探测目标。

## 真实智能体怎么接入

1. **已有 MCP 客户端**在本机向数据端口发送 `POST /mcp`。项目的 [Python 示例](../agents/deterministic.py)构造 JSON-RPC 请求、版本头、方法头、适用的工具名头和请求元数据。现代入口按项目的 `2026-07-28` 子集支持 JSON 和请求级 SSE。旧版 `2025-11-25` 会话入口 `/mcp/legacy` 需另开 `MCPGUARD_LEGACY=on`。具体边界见[协议矩阵](protocol.md)。
2. **接入自己的客户端**时先登记上游、工具映射和允许访问的节点，配置网关路由与授权。客户端使用匹配的数据面凭据，管理页账号仅供管理操作。课程演示的凭据由启动器隔离保管。网页的正常诊断遵循固定依赖图，无需推理。
3. **接入自有模型服务**可参考 [Python 模型适配器](../agents/model_adapter.py)。需要支持工具调用的兼容服务、`MCPGUARD_MODEL_BASE_URL`、`MCPGUARD_MODEL_NAME`、网关数据端口、已登记节点及相应 `MCPGUARD_TOKEN`。本地模式限定 HTTP 回环，云端模式要求 HTTPS 及独立的 `MCPGUARD_MODEL_API_KEY`。适配器请求模型的 `/chat/completions`，在客户端核对工具和参数后才向网关提交 `tools/call`。[接口测试](../tests/integration/u7_model_adapter.py)使用受控提供方夹具。
4. **真实模型证据来自历史 R8**。[本机 Node.js 程序](../tools/r8_claims.mjs#L34)为推理上下文配置 4 个 CPU 线程，通过 WSL 内的 [HTTP 客户端](../tests/integration/r8_http.py)调用网关。提示词指定工具、节点和顺序。8 个保留任务共尝试 24 次，客户端拦下 4 次，实际执行 20 次。固定语法使 8 份报告都可评分，只有 2 份完整正确。[这一结果](r8-findings.md)可说明受约束调用与证据核验的重要性，未覆盖开放式规划或云端实模。本轮网页演示不加载模型。
