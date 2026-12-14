# ADR U5 实际故障位置与稳定选择

已有 direction 继续匹配请求、响应或单个 SSE 事件。显式 injectionPoint 为 pre_request 时，仅接受 request 方向的 HTTP 500、502 或 503 本地故障，网关在联系上游之前生成响应。旧 request 规则仍可在请求处选中、响应处应用。Trace 区分选择方向、实际注入位置、seed、序号、已应用、被策略拦截与连接中断。

规则 selectionKey 为 workflow 时，从 params._meta 的 mcpguard.experiment 对象读取 experimentId、logicalTaskId、logicalOperationId、workflowStepId 和 attemptId，再与 seed 和规则 ID 一同用于概率判定。缺失或不合规的工作流字段使相应规则不命中。普通规则仍使用既有 JSON-RPC ID 的确定性计算。命中记录包含工作流标识。限次、时间窗、序号以及实际网络调度继续影响并发轨迹。

当前验收覆盖本地转发前失败、旧响应位置、策略阻断，以及两个不同 RPC ID 和并发提交顺序的运行之间对照真实故障结果。

`upstream_connect` 在 libcurl 打开套接字时中止，`response_headers` 在收到最终响应头时中止。收到响应头时上游可能已经执行操作，网关记录结果未知。实验注入在观测中保留独立标记。`workflowMatch` 支持以已审计命中的五个工作流字段生成精确规则，计划可放在启动配置指定的有界外部文件中。重放验证命中决策，连接复用和操作副作用以实际流量为准。
