# MCPGuard 2.0 课程交付与续作

## 实现与结果

MCPGuard 让本机 Agent 的工具操作在真实 HTTP/SSE 链路上获得可检查的边界。一次课程演示串起目录变更、指纹隔离、管理审批、上游故障和恢复，并用 Trace 关联 Agent、网关和 MCP 上游。

网关在 WSL2 上用 C11 处理 MCP 请求。libevent 驱动入站 HTTP 与 libcurl multi 上游传输。SSE 分帧与缓冲上限把慢客户端的反压传回上游。请求绑定已发布的配置快照，仍在执行的请求保留其版本。SQLite 持久化审批、配置和审计，运行时数据库等待由工作线程承担。ICU 负责规则所需的 Unicode 规范化，OpenTelemetry 使用有界异步导出。

控制平面使用本机同源端口、独立令牌和 SQLite 审计。浏览器可发布本机预置的候选配置并停止故障。Agent、业务工具和实验脚本分别运行，工具请求必须走网关。参看 [架构及网络生命周期](architecture.md)、[协议矩阵](protocol.md) 和 [U0–U9 验收索引](v2-acceptance.md)。

```mermaid
sequenceDiagram
    participant Agent as Agent
    participant Reactor as C Reactor
    participant Pin as 审批线程
    participant Peer as MCP 上游
    participant Export as 遥测线程
    Agent->>Reactor: tools/call 与 Trace Context
    Reactor->>Peer: 工具定义预检
    Peer-->>Reactor: 当前定义
    Reactor->>Pin: 发送有界指纹检查作业
    Pin-->>Reactor: 返回批准或隔离判定
    Reactor->>Peer: 已批准的工具调用
    Peer-->>Reactor: JSON 或 SSE
    Reactor-->>Agent: 校验后提交响应
    Reactor-->>Export: 提交跨度到有界队列
```

| 实际证据 | 可报告的结果 |
|---|---|
| 真实本地 Qwen CPU 单工具权限试跑 | 允许条件 3/3 返回 HTTP 200，受限条件 3/3 返回 HTTP 403，受限调用无上游跨度。保留了首轮提示未产生工具调用的原始结果。 |
| 流式安全三组 108 个请求 | 透传组出现标记释放，事件检查组和安全缓冲组在该样本中均未释放标记。三组首事件延迟均值分别为 1.00、1.81、26.62 ms。 |
| R0–R5 容错 216 个任务 | 每组 36 个任务。完整完成数分别为 36、12、18、3、1、4，R5 另有 32 个降级完成。 |
| 1.0 与 2.0 配对性能 | 384 个测量请求，24 个配对窗口。8 种负载和调度组合的吞吐差异 95% 区间均跨 0。 |
| 60 秒混合运行 | 3367 个调用，预期正常及恢复 2331 个，数据库锁争用拒绝 1036 个。记录 15382 次 OTLP 导出失败，遥测队列丢弃为 0。 |
| 独立注入位置盲测与后续回放 | O1、O2、O3 对 9 个注入位置样本均未正确定位，3 个正常请求均无误报。O4 在同一批记录上用网关真实应用事件追溯出 9/9 个注入位置。详见 [位置盲测](../results/v2-diagnosis-holdout-20261203/report.json) 和 [开发回放](../results/v2-diagnosis-trace-replay-20261203/report.json)。 |
| 独立上游故障保留集 | 在 27 个真实回环请求中，O3-v2 对 21 个受控故障全部正确定位，6 个正常请求无误报。移除 Trace 后 21 个故障全部弃判。详见 [常规生命周期保留集](../results/v2-natural-transport-20261203/report.json)。 |
| 导出退避与混合运行 | 短配对试验失败批次从 295 降至 6，首次恢复从 0.040 延长至 1.400 秒。30 分钟混合运行共 102,063 个请求，31,404 次锁争用按规则拒绝，遥测队列无溢出，退避期间有 383,720 个采样跨度未导出。详见 [退避配对](../results/v2-otlp-backoff-20261203/comparison.json) 和 [30 分钟窗口](../results/v2-soak-recovery-30m-20261203/summary.json)。 |
| 双上游流式运行 | 120 秒内 1,442 个并发文档调用和 721 个慢读 SSE 完成，721 次客户端取消被网关记录，另外 721 次上游提前关闭得到客户端分块中断证据。详见 [流式运行结果](../results/v2-multi-stream-20261203/summary.json)。 |
| 本地实模三工具诊断 | 正常和不可信日志各 2/2 完成，两个受限任务都由网关拒绝且无上游跨度。这是单个模型与受控夹具的结果。详见 [本地实模工作流记录](../results/v2-local-model-workflow-20261203/verified.csv)。 |

详见 [配置和原始试跑记录](../results/v2-pilot-20261203/README.md)、[盲测保留集及混合负载](../results/v2-addendum-20261203/INDEX.json)、[配对分析](../results/v2-paired-analysis-20261203/report.json) 和 [本地实模结果](../results/v2-model-scope-20261203/verified.csv)。

## 答辩演示顺序

在项目根目录的 Ubuntu 24.04 WSL2 shell 使用现有构建。首次部署执行 `bash deploy/install-deps.sh`。没有前端依赖时先执行 `npm --prefix web-admin ci --legacy-peer-deps`，随后启动完整演示。

```bash
export BUILD_DIR="$HOME/.cache/mcpguard/build"
make demo-v2
```

1. 通过终端打印的管理员地址和令牌打开控制台。查看注册上游，启动「确定性 Agent 诊断」，读取真实任务结果及 Trace。
2. 使用终端打印的 `Run directory` 作为 `DEMO_DIR`。在第二个 WSL 终端执行 `printf 'schema\n' > "$DEMO_DIR/catalog.txt"` 切换夹具定义，再运行 `python3 -B -m tools.demo_v2 --probe "$DEMO_DIR"` 观察 HTTP 403。然后从控制台批准 `catalog__inspect` 的待审指纹，重新探测得到 200。夹具定义切换和探测由本机终端执行。
3. 在控制台发布候选配置，固定探测返回 HTTP 503。点击「停止故障注入」后再次探测，返回 200。管理角色、实验结果和预置动作见 [Web ADR](v2-web-control-adr.md)。
4. 展示真实模型、传输诊断和配对结果。受控链路仿真按 [隔离网络 ADR](v2-network-lab-adr.md) 单独执行。`python3 -B -m tools.demo_v2 --gateway "$BUILD_DIR/mcpguard" --check` 可检查完整 HTTP 序列和实时 Agent 任务。验收记录显示 `200 → 403 → 200 → 503 → 200` 以及一个成功任务和 25 个 Trace 跨度。[端到端演示证据](../results/v2-demo-verified-20261203/report.json)

## C 代码讲解位置

| 关注点 | 文件 |
|---|---|
| 入口、监听与 Reactor | [main.c](../src/main.c)、[proxy.c](../src/net/proxy.c) |
| libcurl socket/timer 回调、释放与传输故障位置 | [upstream.c](../src/net/upstream.c) |
| SSE 分帧、MCP 报文与旧会话 | [sse.c](../src/net/sse.c)、[protocol.c](../src/mcp/protocol.c)、[legacy.c](../src/mcp/legacy.c) |
| 发布与审计、指纹审批线程 | [reload.c](../src/routing/reload.c)、[control_audit.c](../src/routing/control_audit.c)、[approval_worker.c](../src/security/approval_worker.c) |
| 选择故障、隔离与遥测输出 | [fault.c](../src/fault/fault.c)、[resilience.c](../src/net/resilience.c)、[sink.c](../src/trace/sink.c) |

## 依赖与接续点

C 构建依赖 libevent、libcurl、json-c、PCRE2、ICU、SQLite 和 OpenSSL。前端使用锁定依赖，交付包附带构建产物和相应许可声明。实模使用本机已有的 node-llama-cpp 和 Qwen GGUF。[系统版本及许可材料](v2-dependencies.md)

云端实模需要用户已有的已授权端点、模型名和环境变量凭据。默认确定性演示可无 API Key 运行。当前结论适用于这些回环负载、保留集和单模型夹具。更长的稳定性评估、观测诊断泛化及跨环境模型实验仍需独立证据。工作树是无 Git 元数据的目录副本。继续开发以 [最后一次开发记录](v2-progress.md) 和实际文件为准。
