# MCPGuard 2.0 验收索引

| 阶段 | 可复核的验收范围 | 证据入口 |
|---|---|---|
| U0 | 冻结 1.0 历史基线 | [回归基线](v2-regression-baseline.md) |
| U1 | 并发准入、等待、期限及上游隔离 | [准入 ADR](v2-admission-adr.md) |
| U2 | 现代与旧版工具、会话及真实 SDK 链路 | [互操作 ADR](v2-interop-adr.md) |
| U3 | 注册表、版本快照、后台批准、撤销和回滚 | [注册 ADR](v2-registry-adr.md) · [控制 ADR](v2-control-adr.md) |
| U4 | 指纹信任、流式响应提交、隔离操作授权 | [工具信任](v2-tool-trust-adr.md) · [流式安全](v2-stream-security-adr.md) · [操作授权](v2-sink-adr.md) |
| U5 | 故障位置、工作流重放、隔离链路、期限与熔断 | [故障位置](v2-fault-selection-adr.md) · [隔离网络](v2-network-lab-adr.md) · [容错](v2-resilience-adr.md) |
| U6 | 跨进程 Trace、指标、传播记录和独立盲测接口 | [观测 ADR](v2-observability-adr.md) |
| U7 | 确定性诊断、重放、目录夹具、本地模型工具调用。云端实模 BLOCKED | [诊断工作流](v2-diagnosis-workflow-adr.md) · [本地调用原始响应](../results/v2-local-model-20261203/response.json) |
| U8 | 本机同源控制台、只读角色、审计、审批、急停、Trace 图及受限实验运行和结果读取 | [Web 控制 ADR](v2-web-control-adr.md) |
| U9 | 回环试跑、保留集、配对分析、本地模型权限试跑、诊断盲测及 5、15、30 分钟混合运行。云端及超出样本范围的评估待补 | [验证数据](../results/v2-pilot-20261203/README.md) · [配对分析](../results/v2-paired-analysis-20261203/report.json) · [实模工作流](../results/v2-local-model-workflow-20261203/verified.csv) · [位置盲测](../results/v2-diagnosis-holdout-20261203/report.json) · [常规故障保留集](../results/v2-natural-transport-20261203/report.json) · [30 分钟混合运行](../results/v2-soak-recovery-30m-20261203/summary.json) |

## 接续点

已有云端接口适配器通过本地协议夹具，真实云端验收依赖指定的服务端点、模型名和用户已授权凭据。运行入口为 agents.model_adapter，密钥来自 MCPGUARD_MODEL_API_KEY。保留默认无付费的确定性诊断。实际命令、失败和复测记录见 [升级进度](v2-progress.md)。课程报告、演示顺序及 C 代码位置见 [交付说明](v2-delivery.md)。
