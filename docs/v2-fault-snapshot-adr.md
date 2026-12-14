# ADR U3 故障规则快照

schema_version 2 可同时声明 fault_rule_version 和 faults。内嵌配置继续使用现有 seed 和 rules 格式，启动需要显式设置 MCPGUARD_FAULTS=on，并省略 MCPGUARD_FAULT_CONFIG。内嵌规则可按公开名绑定当前注册工具。旧式外部故障规则文件维持原有入口。

工作线程校验候选规则后提交路由状态库，Reactor 发布时交换路由、策略、映射及故障版本。已进入的请求持有原规则，用于后续响应和通知。相同规则版本随路由发布时继续共享命中计数与时间窗。切换不同规则版本、进程恢复或跨版本回滚时，重新开始该规则版本的命中和时间窗。进程内请求序号跨发布连续。持久化记录内容及版本，计数属于实验进程运行状态。

已认证请求可通过 Mcpguard-Fault-Rule-Version 确认绑定的规则版本，Trace 属性为 mcpguard.fault_rule.version。此阶段覆盖网关内已有故障动作的配置发布，真实链路故障、稳定性和性能实验在相应阶段开展。
