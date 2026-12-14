# ADR U3 内容规则快照

在启用动态路由且使用 pattern 或 full 模式时，可在 schema_version 2 配置中同时声明 policy_version 和 policy。policy 沿用 rules 和可选 callsPerSecond。采用内嵌策略时，启动环境省略 MCPGUARD_POLICY。旧的独立策略文件继续支持静态启动。内容规则复用原有 PCRE2、ICU 和检查预算。

工作线程校验并编译候选策略，随后用已有 SQLite 事务提交完整配置。Reactor 在同一快照交换中发布路由与策略。策略版本需要与当前及上一版的内容一致才可重复使用。策略变更使用新的 policy_version，路由参数单独更新时可沿用已有策略版本。总文件上限仍为 4096 字节。认证、模式、速率预算与工具绑定基于启动配置，callsPerSecond 的变更会拒绝热更新。

排队和在途请求固定使用进入时的规则，覆盖目录、参数、最终输出和 SSE 通知检查。审批线程只接收指纹数据，策略拒绝原因保留于 Reactor 侧，因此取消请求后后台作业不持有对旧规则的引用。HTTP 响应使用 Mcpguard-Policy-Version，Trace 使用 mcpguard.policy.version。重启与单步回滚恢复 SQLite 中的完整配置。

此增量覆盖普通内容规则更新。紧急撤销、注册映射和故障规则的动态版本、管理接口仍需独立验收。
