# ADR U6 跨进程观测与盲测

通过 MCPGUARD_PY_TRACE_LOG 为本地 Python Agent 和样例服务启用 JSONL。HTTP traceparent 及 MCP 元数据承载相同上下文，C 网关继续使用原异步 OTLP 导出。工具运行、排队、故障、重试和降级的事件各自记录父节点或显式关联。tools.trace_report --graph 接受多个 JSONL，保留父子、数据依赖、观察关联和缺失端点，原默认报告仍沿用历史定义。

/metrics 添加已结束代理请求、上游传输与队列驻留的时长合计及计数，并报告工具策略决策、实际故障、重试、断路状态和遥测失败。请求时长计数覆盖进入代理生命周期的请求。熔断值 0、1、2 对应 closed、open、half-open。标签使用固定枚举和已注册服务器名。

独立定位程序读取经过筛选的 JSON，HTTP、Trace、队列、熔断与实际链路计数按 O1、O2、O3 逐级进入。评估器持有独立真值。定位程序的独立进程只收到观测文件路径。七个隔离样例用于验收结果来源和正确性，正式泛化评估在 U9 进行。

U9 可显式启用 O4，传入可信的本机网关 JSONL。它在同一 Trace 内核对唯一的接收跨度和唯一的真实应用事件，并核对父跨度及 HTTP 状态。歧义、缺失和未应用记录使用 O3。O4 回放记录了可确认的实验注入位置，未知原因诊断仍需独立样本。保留集和回放说明见 [升级进度](v2-progress.md)。

O3-v2 使用常规上游 Trace 的生命周期字段。`submitted` 表示 easy handle 已加入 libcurl multi，`connect_us` 仅在 libcurl 返回正时长时出现，`uploaded_bytes` 是 libcurl 计数，不能证明上游收到完整请求。最终响应头标志来自结束头部的回调，响应体标志来自写入回调。失败分类与数值 CURLcode 来自 libcurl，内部取消单独标记。O3-v2 使用筛选后的请求记录，避免从注入事件推断位置。它可以报告连接或响应阶段的可见失败，不能仅凭这类记录定位链路的物理根因。

OTLP 后端不可用时，导出线程在 100 ms 至 2 秒间指数退避。退避期间继续写本地审计，采样跨度通过 `mcpguard_telemetry_backoff_spans_dropped_total` 计数，队列溢出单独统计。恢复后第一批符合发送条件的真实跨度用于探测。未确认的失败批次、传输失败、HTTP 非成功应答和无效或部分成功的 OTLP 回复分别纳入指标。恢复延迟需要与失败期间的导出频率和跨度损失一起判断。

指纹审批工作线程在返回原判定时同时返回排队及处理耗时。网络线程累计 `mcpguard_pin_worker_queue_us_total` 和 `mcpguard_pin_worker_work_us_total`，同时报告待处理数、完成数与不可用的指纹观察数。处理耗时覆盖工作线程内的观察、事务以及结果准备，无法单独分解 SQLite 锁等待。

2.1 的 OTLP 确认按批次计数。采集器返回零拒绝并附警告时，整批计入已确认。正数且在批次范围内的拒绝计数更新已接受与未确认跨度总量。单条跨度的身份未知，因此按保留类别的已确认计数只在整批被确认时增加。无效确认或传输中断只增加未确认数。部分确认及未确认批次均不由应用重新排队。仅 OTLP 工作线程按批次关闭 HTTP 连接，防止复用连接丢失响应时由 libcurl 重发 POST。[OTLP 协议](https://opentelemetry.io/docs/specs/otlp/) · [libcurl 连接选项](https://curl.se/libcurl/c/CURLOPT_FORBID_REUSE.html)
