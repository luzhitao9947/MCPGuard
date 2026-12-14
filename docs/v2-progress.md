# MCPGuard 2.0 升级进度

## U0 已通过

源码与历史证据已比对冻结。普通和 Sanitizer 各 9 项通过，演示和串行全量实验完成。实验及构建使用新的独立目录。详见 [U0 回归基线](v2-regression-baseline.md)。

## U1 已通过本轮验收

原版及仅加观测的版本先各运行 32 槽压力检查，分别观测到全局准入拒绝、上游真实 HTTP 503 和故障规则 HTTP 503。新版本用不同原因标签与计数器区分。后续加入可配置全局/上游预算、有界 FIFO、排队超时、应用 Deadline 和资源指标。默认 32 槽，队列及应用 Deadline 关闭。

初次裸 socket 回归表明，已完整接收而等待的 HTTP 请求仅凭 EV_CLOSED 可能感知不到 RST。队列阶段加入单次可读性观察，以不消费数据的方式检测复位或 EOF。修复后验证 FIFO 次序、队列满、排队断开、RST、写半关闭的现有限制、超时、上游隔离和退出回收。两个并发慢 SSE 客户端分别完整接收 185 条通知和一个最终结果。

| 最新命令与检查 | 实际结果 |
|---|---|
| make test | 10 通过，0 失败，0 未运行 |
| make asan | ASan/LSan/UBSan 10 通过，0 失败，0 未运行 |
| 原版和诊断版 u1_capacity.py 归因测试 | 两种二进制均通过受控归因检查 |
| Valgrind 定向队列及退出用例 | 1 通过，零错误、退出堆块为零 |
| make benchmark-v2 | 58 个测量窗口，6492 条逐请求记录，已重算分组数与 SHA-256 |

最终编译使用 /home/lzt/.cache/mcpguard/u1-final，命令日志在 /home/lzt/.cache/mcpguard/u1-evidence-20261124T023854Z。Valgrind 日志在 /home/lzt/.cache/mcpguard/u1-valgrind.GEOsRF。配对实验数据见 [逐请求记录](../results/u1-capacity-20261124/requests.csv)、[汇总表](../results/u1-capacity-20261124/performance_v2.csv) 与 [摘要及哈希](../results/u1-capacity-20261124/summary.json)。

并发 100、固定 32 槽时，两轮 106 个 503 全部记录为 gateway_global_limit。无队列、48 槽仍有 77 个 503。32 槽、开启 FIFO 的两轮均完成 120/120，成功请求排队时间 p95 为 28.7、31.4 ms。上游隔离加 FIFO 的同负载两轮也各完成 120/120，排队时间更长，不能据此宣称隔离提升吞吐。大型 SSE 的本轮可观测应用缓冲峰值为 96,278 字节。

边界详见 [准入 ADR](v2-admission-adr.md)。真实活跃物理连接数、库内部及内核缓存仍无完整观测。已提交 SSE 的请求到期通过断开处理。FIFO 可能队首阻塞。安全检查与消息修改的次序、静态路由和 SQLite Reactor 路径仍按 U3/U4/U5 的独立门槛继续完善。

## U2 工具子集已通过本轮验收

WSL 初次启动失败，恢复后重跑 U1 基线，10 通过、0 失败。当前普通和 ASan/LSan/UBSan 回归各 11 通过、0 失败、0 未运行，make interoperability-test 和 make demo 通过。M6 的两轮历史结果共 10 个文件的哈希一致。

实际 HTTP 回归覆盖两个方向的版本转换、会话容量和过期、取消、DELETE、同会话 SSE 重放及跨会话/跨流拒绝。用官方 Python SDK 1.26.0 独立验证初始化、目录、调用、DELETE，并使用其无会话和有会话的 FastMCP 服务器完成旧版出站联调。SDK 夹具合法返回文本内容时，探针按实际内容形式校验结果。WSL 环境通过 Windows 下载 Linux wheel 并离线安装独立 SDK 环境。实测日志保存在 /home/lzt/.cache/mcpguard/u2-final-evidence-20261124T085435Z。

完整边界见 [U2 ADR](v2-interop-adr.md)。仅声称工具子集，旧版新建 GET 通知流、上游自动恢复、跨操作上游业务会话及现代高级扩展仍未验收。

U2 出站定向 Valgrind 运行 3 个网关进程，均为零错误。两个进程退出时堆块为零，full 模式的进程保留 344 字节可达内存，未报告 definite/possible 泄漏。日志在 /home/lzt/.cache/mcpguard/u2-valgrind.D91dOr。

## U3 进行中，启动配置增量已通过

新文件 routes.example.json 描述两个既有绑定，启动时验证并固定 config_version，原有位置参数依旧通过回归。实测验证运行中磁盘编辑不影响活动版本，重启后采用新端口与版本，Trace 保留请求开始时的配置版本，配置也可以选用已验收的旧出站。冲突、错误版本、未知绑定、超限文件和 FIFO 路径拒绝启动。

首次 U3 全套为 11 通过、1 失败，失败来自 Python 测试夹具的导入顺序。修正后，以 /home/lzt/.cache/mcpguard/u3-startup 构建并串行重跑 make test、make asan 和 SDK 互操作探针。普通及 Sanitizer 各 12 通过、0 失败，三项真实 SDK 链路复验成功。日志位于 /home/lzt/.cache/mcpguard/u3-startup-final-20261124T090742Z。历史数据的 10 个文件哈希复核一致，未重新进行性能实验。

下一子任务是基于 [启动配置 ADR](v2-startup-config-adr.md) 扩展多上游注册表和稳定服务器身份。热切换、管理接口、规则与审批版本持久化均待独立验收。

### U3 注册、身份审批与目录缓存增量已通过

WSL 工程基线 make test 为 12 通过、0 失败。方案使用 schema_version 2 的启动注册表，每项声明唯一服务器身份、回环端口、协议和一个原始工具名，公开名由网关固定命名空间生成。实测四个注册上游，其中失联分支不影响可用目录分支；实际路由及每上游预算用独立回环服务验证。新增观测为最近一次完成的上游任务状态。

注册表中的 full 审批使用独立的数据库键和绑定端口及协议的摘要。换端口但工具定义相同的服务重新进入隔离，旧摘要无法批准当前候选；定向测试还验证 SQLite 写锁期间拒绝业务以及原有经典审批记录可继续使用。首次要显式审批。缓存只对现代 security off 上游的已验证公共目录生效，受上游 TTL 和本地上限共同约束。回归覆盖命中、TTL 到期、private 不缓存和 pattern/full 持续检查。

最终以 /home/lzt/.cache/mcpguard/u3-registry 构建。make registry-test 为 2 通过、0 失败，make test 和 make asan 各为 13 通过、0 失败，make demo 与真实 SDK 三链路复验通过。命令日志位于 /home/lzt/.cache/mcpguard/u3-registry-evidence-20261124T093051Z。Valgrind 定向缓存回归的 4 个网关进程均零错误，其中两个退出堆块为零，两个保留 344 字节可达内存，未报告 definite/possible 泄漏。日志位于 /home/lzt/.cache/mcpguard/u3-registry-valgrind.eFaNIr。复核 M6 两轮、U0 和 U1 已保存结果的工件 SHA-256 一致。此增量未重跑性能实验。

U3 整体仍在进行中。当前适配一项注册上游对应一个工具，配置在启动时发布。下一子任务是同一个上游的多工具目录映射，随后验证动态快照、数据库与控制平面分离及更新回滚。参见 [注册 ADR](v2-registry-adr.md)。

### U3 同上游多工具目录映射增量已通过

WSL2 开工回归 13 项通过、0 失败。工作区无 Git 元数据，以开工快照核对差异；M6 两轮及 U0/U1 已保存结果的工件 SHA-256 再次核验一致。

schema_version 2 现支持一个上游配置最多 8 个原始工具，既有 tool 字段与新增 tools 数组二选一。tools/list 仍按物理上游建立分支与缓存，工具调用保留实际选定的注册工具，并由所在上游承受准入占用。完整模式按工具检查定义、显式审批、结构和输出。单页目录整页验证通过后才处理审批状态；重复或未注册条目拒绝对应分支。目录顺序变化不触发新审批，变更或移除一个工具不会自动批准或隔离同上游的其他工具。

实测验证同一上游的两种工具共享并发预算，独立上游仍可调用。普通与 Sanitizer 的新增定向复测也验证了二者的每秒速率独立计数。目录命中仍按各物理上游保存，保留原有安全模式隔离。

最终构建目录为 /home/lzt/.cache/mcpguard/u3-tools。make registry-test 为 3 通过、0 失败；make test 和 make asan 各为 14 通过、0 失败；make demo 与三条官方 SDK 互操作链路通过。新增速率断言后的 u3.multitool 在普通和 ASan 构建上各连续通过两次。日志位于 /home/lzt/.cache/mcpguard/u3-tools-evidence-20261124T094543Z。多工具审批定向 Valgrind 的 5 个进程均为零错误，4 个进程退出时堆块为零，1 个保留 344 字节可达内存；证据位于 /home/lzt/.cache/mcpguard/u3-tools-valgrind.bnwmpw。没有重跑性能实验。

U3 整体仍在进行中。下一子任务是有界动态快照发布，验证在途请求持有旧版本、无效新配置拒绝发布、数据库成功写入后才生效以及配置回滚。参见 [注册 ADR](v2-registry-adr.md)。

### U3 有界动态路由快照增量已通过

开工前在 WSL2 Ubuntu 24.04 执行 make test，14 项通过。工作区缺少 Git 元数据，以开工源码副本核对差异。M6 两轮、U0 和 U1 汇总所记录的 14 个工件 SHA-256 一致。

schema_version 2 现在可通过本地信号提交并发预算和目录缓存时限，支持 SQLite 提交后发布、回滚及重启恢复。候选文件和 SQLite 操作由工作线程处理。排队和在途请求持有原版本；下一次准入采用当前预算。旧版本目录回复无法覆盖新缓存。HTTP 响应和 Trace 使用请求绑定的配置版本。full 模式继续使用原认证、审批和完整目录预检。

新增 u3.snapshot 使用真实回环 HTTP、受控上游和 SQLite。覆盖提交阶段和回滚写入的锁竞争、排队与在途请求、更新中的完整模式预检、失败审批、非法预算、重排工具、变更端口、版本冲突、超长文件、FIFO、迟到目录响应、版本追踪和重启恢复。在修正测试夹具的 HTTP 连接管理及受保护指标读取后，普通和 ASan/LSan/UBSan 全量套件各 15 项通过。增加 Trace 断言后，u3.snapshot 在两种构建各连续通过三轮。最后执行 make registry-test，4 项通过。make demo 和三条 SDK 互操作链路通过。本轮构建目录为 /home/lzt/.cache/mcpguard/u3-snapshot，构建及执行日志位于 /home/lzt/.cache/mcpguard/u3-snapshot-evidence。

U3 后续验收包含策略、注册映射和故障规则的独立版本与并发发布、紧急撤销、管理接口，以及业务审批写入迁出 Reactor。本轮验证覆盖上述有界路由增量，性能沿用保存的历史结果。参见 [动态快照 ADR](v2-snapshot-adr.md)。

### U3 业务指纹持久化增量已通过

WSL2 Ubuntu 24.04 先重跑现有基线，make test 15 项通过。该工作区缺少 Git 元数据，用开工源码副本核对差异。M6 两轮、U0 和 U1 的 14 个历史工件 SHA-256 一致。

完整模式的业务指纹观察和审批校验由独立 SQLite 线程执行。Reactor 按上游分支提交最多 8 项指纹，单工具调用只提交所选工具。作业上限 32，数据库不可用或队列饱和时拒绝未经确认的调用并从目录隐藏对应条目。断开或超时会解除请求回调，迟到结果无法触发业务转发。保留 tool_pins_v1、现有指纹及 CLI 审批语义。

新增 u3.approval_worker 使用真实回环 HTTP 和 SQLite。它在读事务阻止提交时观察到拒绝及无新增记录，在写锁期间观察到审批失败和待审记录保留。测试钩子暂停 sqlite3_step 后，网关继续处理 server/discover、连接断开和期限到达。保持该暂停并发提交 40 个已审批调用，32 项占用审批作业，8 项收到 HTTP 403 与 baseline_unavailable，释放后正常业务恢复。钩子只链接在集成测试库中。

最终普通和 ASan/LSan/UBSan 全量套件各 16 项通过。构建目录为 /home/lzt/.cache/mcpguard/u3-approval，命令输出位于 /home/lzt/.cache/mcpguard/u3-approval-evidence。此次执行覆盖既有 M6 冒烟，正式实验及性能数据沿用历史记录。

U3 整体仍在进行中。策略、注册映射和故障规则独立版本的并发发布、紧急撤销及管理接口仍待验收。参见 [业务审批 ADR](v2-approval-worker-adr.md)。

### U3 内容规则快照增量已通过

开工前在 WSL2 Ubuntu 24.04 上执行 make test，16 项通过。复核 M6 两轮、U0 和 U1 记录的 14 个工件 SHA-256 一致。工作区缺少 Git 元数据，改动与开工源码副本对比通过空白检查。

schema_version 2 可同时携带 policy_version 与 policy。工作线程先编译内容规则、校验上游和速率预算，再持久化整个快照。Reactor 在提交后发布，已排队和在途请求持有原策略。参数、目录、最终输出和 SSE 通知共用绑定策略。SQLite 审批线程只接触指纹数据，旧策略原因的所有权留在 Reactor。HTTP 和 Trace 提供独立策略版本。

u3.policy_snapshot 验证读锁阻止 SQLite 提交、两个策略版本下并发的真实工具调用与目录请求、参数和目录规则变更、非法 PCRE2 和策略字段、速率预算变更、版本复用冲突、重启恢复及回滚。相同策略的路由版本更新通过，HTTP 和 Trace 的版本一致。

make test 与 make asan 各 17 项通过。u3.policy_snapshot 在普通和 ASan/LSan/UBSan 构建上各连续通过三轮，官方 SDK 三条回环互操作链路通过。构建目录为 /home/lzt/.cache/mcpguard/u3-policy，证据位于 /home/lzt/.cache/mcpguard/u3-policy-evidence。正式历史实验数据沿用存档。

U3 的后续验收包括注册映射和故障规则的动态版本、紧急撤销与管理接口。参见 [策略快照 ADR](v2-policy-snapshot-adr.md)。

### U3 工具映射快照 VERIFIED

schema_version 2 配置声明 catalog_version 后，可在固定服务器槽位中动态增加、移除、重排工具。普通请求固定使用所属快照。新工具继续经过显式审批，旧版映射继续严格验证上游目录。限流按公开工具名记录，热发布不重置当前秒的计数。

修改了 route_config.h、security.h、trace.h、config.c、reload.c、policy.c、proxy.c、main.c、context.c、CMakeLists.txt 及 u3_registry_live.py。WSL2 在 /home/lzt/.cache/mcpguard/u3-registry-live 执行 make build，再经 CTest 运行 m3.integration、u3.multitool、u3.policy_snapshot、u3.registry_live，4 项通过。在 u3-registry-live-asan 执行 -DMCPGUARD_SANITIZE=ON 的构建和 ASan/LSan/UBSan 定向 u3.registry_live，1 项通过。日志在 /home/lzt/.cache/mcpguard/u3-registry-live-evidence。

下一项为故障规则版本化及热发布。服务器身份及地址热更新、紧急撤销、管理接口仍待独立验收。 [注册 ADR](v2-registry-adr.md)

### U3 故障规则快照 VERIFIED

schema_version 2 可在原有故障功能显式开启时持久化并热发布内嵌故障规则。旧请求仍按原快照完成。路由更新复用同版本命中限制，跨版本切换、回滚和重启重新开始实验时间窗。无效规则、版本复用冲突和 SQLite 忙拒绝发布。

修改了 route_config.h、fault.h、proxy.h、trace.h、fault.c、config.c、reload.c、proxy.c、main.c、context.c、CMakeLists.txt 及 u3_fault_snapshot.py。WSL2 执行 make build 和定向 CTest，m4.integration、m5.integration、u3.registry_live、u3.fault_snapshot 4 项通过。ASan/LSan/UBSan 定向 m4.integration 和 u3.fault_snapshot 两项通过。日志位于 /home/lzt/.cache/mcpguard/u3-fault-live-evidence。

下一项为独立于配置回滚的紧急撤销。 [故障快照 ADR](v2-fault-snapshot-adr.md)

### U3 紧急撤销 VERIFIED

修改 revocation.h、revocation.c、route_reload.h、proxy.h、net_stats.h、reload.c、proxy.c、stats.c、main.c、CMakeLists.txt 和 u3_revocation.py。SQLite 原子追加撤销，Reactor 隐藏目录项并中断受影响请求。实测提交遇锁、候选部分非法、旧快照上的调用、已发送进度事件的 SSE 中断、配置回滚和重启。SSE 用例首次把 JSON 转义斜杠当作原始文本比较，现按 JSON 解析并通过复测。证据位于 /home/lzt/.cache/mcpguard/u3-revocation-evidence 及后续管理增量的同一受影响路径复测。

### U3 本地管理和阶段验收 VERIFIED

修改 route_reload.h、security.h、reload.c、main.c、policy.c、CMakeLists.txt 和 u3_admin.py。独立回环端口用专用令牌受理配置发布、回滚和撤销。受理返回编号，后续状态读取确认完成结果。管理端和数据端的路径、令牌及 Origin 校验分别覆盖。WSL2 执行 make build 后定向 CTest 的 m3.integration、u3.startup_config、u3.policy_snapshot、u3.fault_snapshot、u3.revocation、u3.admin 共 6 项通过。ASan/LSan/UBSan 定向 u3.approval_worker、u3.revocation、u3.admin 共 3 项通过。日志位于 /home/lzt/.cache/mcpguard/u3-admin-evidence。

U3 已达到本地有界注册、独立快照版本、并发发布、审批持久化、撤销及回滚的验收范围。服务器身份和地址由启动配置约束。Web 管理与角色审计在 U8 验收。下一项进入 U4 工具信任的定义与审批历史。 [本地控制 ADR](v2-control-adr.md)

### U4 工具信任、指纹历史及字段级差异 VERIFIED

经典绑定新增显式首次审批模式。SQLite 可选状态历史兼容现有审批表。指纹观察同时记录描述、输入结构、输出结构和工具注解的摘要。只读 CLI 显示批准和待审状态与变化字段。无历史的旧库仍可按原模式运行。观察失败或数据库无法提交时，历史与指纹同时回滚。

修改 baseline.h、security.h、baseline.c、policy.c、approval_worker.c、proxy.c、main.c、CMakeLists.txt、u4_pin_history.py。普通定向 m3.integration、u3.approval_worker、u4.pin_history 三项通过，Sanitizer 定向 u3.approval_worker、u4.pin_history 两项通过。字段投影扩大了审批作业包，第一轮触发套接字耗尽并提前拒绝，改为按实际指纹数发送后，32 作业边界重新实测通过。日志位于 /home/lzt/.cache/mcpguard/u4-trust-evidence。

下一项为 U4 流式安全的显式缓冲模式与响应提交点。 [工具信任 ADR](v2-tool-trust-adr.md)

### U4 有界流式结果与响应提交点 VERIFIED

完整模式可在策略中用 secureStreamTools 指定工具，接收 SSE 时暂缓响应提交，丢弃进度通知，最终业务结果通过 16 KiB 限额、内容规则与结构检查后才发送。拒绝时直接返回 HTTP 403。Trace 记录提交阶段、释放事件计数及最终结果大小。

修改 security.h、trace.h、policy.c、proxy.c、context.c、CMakeLists.txt、u4_secure_stream.py。普通 CTest 的受影响 m2.integration、m3.integration、m5.integration、u3.policy_snapshot、u3.revocation 各通过。新增用例初次因测试最终事件缺少协议要求的 resultType 而失败，补齐后单独通过。Sanitizer 定向 m2.integration、u3.revocation、u4.secure_stream 3 项通过。日志位于 /home/lzt/.cache/mcpguard/u4-stream-evidence。

下一项为 Sink-aware Policy，通过可信调用者、实际目的地、数据范围及资源约束控制有副作用的操作。 [流式安全 ADR](v2-stream-security-adr.md)

### U4 操作后果授权及阶段验收 VERIFIED

完整模式新增 sinkRules，依据服务端绑定的调用者和结构化调用参数检查操作、目的地、数据范围、字节预算。批准指纹和输入结构通过后才进入后果授权。真实回环受控执行器覆盖模拟状态变更、临时目录写入、回环数据外发及本地实验动作。每种被拒操作均验证无副作用，放行操作均核对真实结果。

修改 security.h、trace.h、policy.c、proxy.c、context.c、CMakeLists.txt，增加 servers/sinks.py、u4_sink_scope.py 和 u4_sink_executor.py。首轮执行器目录用了现有 Schema 子集不支持的 enum，改用字符串边界并在执行器校验允许值后通过。WSL2 普通定向 u3.policy_snapshot、u4.pin_history、u4.secure_stream、u4.sink_scope、u4.sink_executor 共 5 项通过，末三项 ASan/LSan/UBSan 通过。日志位于 /home/lzt/.cache/mcpguard/u4-sink-evidence。

U4 在本地隔离范围完成工具信任、流式提交及后果授权验收。量化误报、真实操作成功率和流式开销留在 U9。下一项进入 U5，先分离规则匹配阶段和实际注入位置。 [操作授权 ADR](v2-sink-adr.md)

### U5 故障位置与工作流稳定选择 VERIFIED

显式 pre_request HTTP 故障在联系上游前生效。旧 request 选择规则仍在响应阶段施加。Trace 记录选择方向、实际位置、seed、序号、应用或阻断状态。可选工作流键用实验、任务、逻辑操作、步骤和尝试 ID 判定概率。两次分别提交 24 个工作流调用，改变 JSON-RPC ID 和提交顺序后实际故障结果一致。真实上游调用计数和 Trace 命中数量同时核对。

修改 fault.h、trace.h、fault.c、context.c、proxy.c、CMakeLists.txt，新增 u5_fault_points.py、u5_workflow_fault.py。普通定向 m4.integration、m5.integration、u5.fault_points、u5.workflow_fault 4 项通过。Sanitizer 定向 u3.fault_snapshot、u5.fault_points、u5.workflow_fault 3 项通过。工作流首次编译缺少 Trace 对故障类型的声明，补齐头文件后复测。日志位于 /home/lzt/.cache/mcpguard/u5-point-evidence 与 /home/lzt/.cache/mcpguard/u5-workflow-evidence。

下一项为 WSL2 隔离网络实验及故障治理。 [故障选择 ADR](v2-fault-selection-adr.md)

### U5 WSL2 隔离链路实验 VERIFIED

新增 network_lab/run.py 和 v2-network-lab-adr.md。使用 rootless unshare、veth 和 tc netem，在独立 Agent、网关和上游命名空间运行真实 MCP 调用。实验检查基准、故障、清除和恢复，记录 tc 包计数。第一次网关启动等待超时，延长就绪等待并加入独立 PID 命名空间回收后完成复测。

实测 python3 -B -m network_lab.run --gateway /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --profile 分别用 delay、jitter、loss、duplicate、reorder、rate、link-down。100% 丢包轮收到 HTTP 504，tc 记录 4 个丢包。链路关闭轮收到 HTTP 502。两轮恢复均返回 HTTP 200 和 DOC-001。其余模式在故障配置下返回正确文档并记录通过 netem 的数据包。本轮证据位于 /home/lzt/.cache/mcpguard/u5-network-evidence。上述为机制冒烟，综合性能实验沿用 U9 节点安排。

下一子任务是上游剩余时间预算和熔断治理。 [隔离网络 ADR](v2-network-lab-adr.md)

### U5 分上游熔断 VERIFIED

新增 resilience.h、resilience.c 和 u5_circuit.py，修改 proxy.h、net_stats.h、proxy.c、stats.c 与 CMakeLists.txt。MCPGUARD_CIRCUIT_FAILURES 默认 0，启用后每上游独立累计传输失败。MCPGUARD_CIRCUIT_OPEN_MS 控制冷却时间。冷却后只允许一个真实探测，拒绝给出 gateway_upstream_circuit_open。旧一代在途请求完成不会撤销新断路状态。探测取消会重新冷却。缓存、网关合成故障及本地提交错误不计为上游失败。

WSL2 执行 make build 和 CTest 定向 u1.capacity、u3.approval_worker、u5.circuit，3 项通过。Sanitizer 构建定向 u3.approval_worker、u5.circuit，2 项通过。日志位于 /home/lzt/.cache/mcpguard/u5-resilience-evidence。下一项将全局剩余时限下传到每次上游传输，并记录不明业务结果。

### U5 剩余期限、有限目录重试与阶段验收 VERIFIED

新增 u5_deadline.py、u5_catalog_retry.py，修改 proxy.h、upstream.h、trace.h、proxy.c、upstream.c、context.c 和 CMakeLists.txt。业务预检消耗部分全局预算后，向 libcurl 下传剩余期限，对结果未知调用记录独立状态。可选目录重试至多两次，支持退避、抖动及剩余预算检查，实际业务仅送达上游一次。

定向 make build 后执行 CTest。在 /home/lzt/.cache/mcpguard/u5-deadline-evidence 中，u1.capacity、u2.interop、u4.secure_stream、u5.circuit、u5.deadline 五项通过。最终 /home/lzt/.cache/mcpguard/u5-retry-evidence 中，u3.approval_worker、u5.circuit、u5.deadline、u5.catalog_retry 共四项普通测试通过，后三项 ASan/LSan/UBSan 通过。

U5 已验收本地实际故障位置、稳定工作流选择、WSL2 隔离链路故障和基本容错治理。多级业务工作流的重试放大实验继续在 U7 与 U9 验收。下一项进入 U6，先连接 Agent、网关和上游的真实 Trace。 [容错 ADR](v2-resilience-adr.md)

### U6 跨进程 Agent、网关及上游 Trace VERIFIED

新增 servers/telemetry.py 和 u6_process_trace.py，修改 agents/deterministic.py、servers/documents.py、servers/operations.py 及 CMakeLists.txt。Python 进程可显式开启 JSONL 记录，Agent 生成工作流、步骤及客户端跨度，上游记录服务及实际工具执行。HTTP 和 MCP 元数据传播同一 Trace Context。测试启动独立 Agent、C 网关、MCP 服务，观察到同一 Trace ID、真实父子链、双载体一致性和正确业务文档。

WSL2 执行 make build 后运行 CTest 定向 m1.integration、m5.integration、u6.process_trace，3 项通过。输出在 /home/lzt/.cache/mcpguard/u6-trace-evidence。下一项补齐运行指标和队列跨度，再扩展传播图及独立定位。

### U6 运行指标、传播关系及盲测 VERIFIED

修改 net_stats.h、trace.h、stats.c、proxy.c、upstream.c、main.c、sink.c、recovery.py、telemetry.py、trace_report.py 及 network_lab/run.py，新增独立诊断、评估和三项测试。运行指标报告真实队列、上游传输、策略决定、失败导出和断路状态。实际 Agent 降级流程产生重试、降级、数据依赖和 Span Links。分析器保留观察关联与未知边界，历史放大率定义保留。

普通定向 u6.metrics、u6.trace_graph、u6.diagnosis 3 项通过。受影响的 m6.recovery 定向通过，ASan/LSan/UBSan 的 u5.circuit、u6.process_trace、u6.metrics 3 项通过。执行 python3 -B tests/integration/u6_diagnosis.py <网关> --network --output <新目录> 得到七例，其中六例真实故障，含 WSL2 netem 丢包。O1 六例均弃判，O2 定位 5/6、类型 4/6，O3 两项均为 6/6。输入、真值、各级预测、原始 Trace 和报告保存在 /home/lzt/.cache/mcpguard/u6-diagnosis-evidence/isolated-casebook-final，属于机制验收样本。

下一项进入 U7。 [观测 ADR](v2-observability-adr.md)

### U7 确定性诊断 DAG VERIFIED

增加 agents/diagnosis_workflow.py、servers/network_diagnostics.py、u7_diagnosis_workflow.py，修改 deterministic.py 与 CMakeLists.txt。并行读取登记节点的日志和真实网关指标，随后通过 C 网关调度同一登记节点的实际 TCP 探测。测试验证并行屏障、真实连接接收、登记之外拒绝、一次共享重试及到期取消。WSL2 定向 u7.diagnosis_workflow、u6.process_trace、u6.trace_graph 3 项通过。证据在 /home/lzt/.cache/mcpguard/u7-workflow-evidence。

本地实模 BLOCKED。Windows 和 WSL 当前未发现 Ollama 运行程序，WSL 见到 RTX 5060 Laptop 8151 MiB、4 个 CPU 和约 5.8 GiB 内存。云端实模 BLOCKED，WSL 当前无已配置的模型端点或相关凭据。后续先推进重放、模型适配器和实验工具，保留独立的实模验收。

### U7 回环应用测量、Replay 与模型接口 VERIFIED

增加 agents/replay.py、agents/model_adapter.py 和 u7_model_adapter.py，扩展诊断 Agent、服务及 u7_diagnosis_workflow.py。定向 CTest 的 u7.diagnosis_workflow 与 u7.model_adapter 两项通过。实际工具测量固定回环 HTTP 延迟及 64 KiB 传输，重放通过真实网关且拒绝计划外工具。模型协议夹具验证受限工具转换、不给模型直接输出原始日志文本及按记录重放。日志位于 /home/lzt/.cache/mcpguard/u7-workflow-evidence。

真实本地与云端模型验收仍为 BLOCKED，等待可用运行时和已有凭据。无付费模式已可运行。下一项可独立进行 U8 控制面角色、持久化审计和 Web 基础。 [诊断工作流 ADR](v2-diagnosis-workflow-adr.md)

### U8 只读角色、事务审计、故障急停和管理审批 VERIFIED

增加 control_audit.h、control_audit.c、admin_web.h、admin_web.c、u8_roles_audit.py、u8_fault_stop.py、u8_web.py、u8_approval.py，修改路由控制、基线审批、代理和启动入口。普通定向 u7.diagnosis_workflow、u8.fault_stop、u8.web、u8.approval 四项通过。ASan/LSan/UBSan 对后三项均通过。测试从运行中的管理端覆盖读写隔离、审计写失败时回滚、待审批准后实际工具调用、持久化急停、同源边界和证据读取。日志位于 /home/lzt/.cache/mcpguard/u8-control-evidence。

React、TypeScript、Vite 与 ECharts 前端通过 npm 构建及实际产物 HTTP 服务验收。生成真实诊断工作流、Trace 图及实验报告的控制台示例目录为 /home/lzt/.cache/mcpguard/u8-control-evidence/display-run。从 WSL 直接启动 Windows Chrome 遇到互操作限制，Windows 工具启动受自动策略限制。改在应用内浏览器打开真实控制台，使用本地测试只读令牌核对注册工具、运行指标和 O1/O2/O3 实验记录。同时通过真实静态产物的 HTTP 鉴权、同源和控制操作测试。下一项继续 U9 独立配对实验。 [Web 控制 ADR](v2-web-control-adr.md)

### U9 流式安全配对试跑 VERIFIED

新增 tools/v2_stream_experiment.py。启动直通、完整模式事件检查、同一完整策略下的安全缓冲，实际回环 SSE 三轮独立进程并轮换运行顺序。每种模式各有 12 个正常、12 个末帧标记和 12 个进度标记样本，共 108 次。三组正常任务各完成 12/12。直通组两类标记分别释放 12/12，事件检查及安全缓冲两类分别为 0/12。

WSL2 执行 python3 -B -m tools.v2_stream_experiment --gateway /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --per-case 4 --output /home/lzt/.cache/mcpguard/u9-stream-evidence/pilot-02。保存逐请求与逐进程 CSV、摘要和源码、二进制、配置、数据指纹。此为单一回环合成负载试跑，后续继续广泛负载和真实模型验收。下一项是容错 R0–R5 配对试跑。

### U9 容错 R0–R5 配对试跑 VERIFIED

新增 tools/v2_resilience_experiment.py。用两路真实回环 MCP 服务，六组各三轮、每轮 12 个相同逻辑任务。实际变化包括目录瞬时或持续失败、只读工具瞬时或持续失败及慢响应。重复间用固定种子改变任务顺序。记录实际网关请求、上游到达、完整和降级状态。R0–R5 的完整任务分别为 36、12、18、3、1、4，每组分母 36。R5 另有 32 个算术降级，只计入降级。熔断组完整率下降，原样保留。

WSL2 执行 python3 -B -m tools.v2_resilience_experiment --gateway /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --output /home/lzt/.cache/mcpguard/u9-resilience-evidence/pair-01。数据包含 216 条任务、真实上游和逻辑请求 CSV、逐轮计数与配置和证据摘要。下一项为新安全消融及 1.0/2.0 配对性能。

### U9 安全、性能及运行条件配对试跑 VERIFIED

新增 tools/v2_security_experiment.py、v2_performance_experiment.py、v2_operations_experiment.py 和 v2_archive.py。在 CMakeLists.txt 与 policy.c 增加独立编译的原始模式对照。标准构建和既有 full 路径继续使用 ICU。受影响的 m3.integration 与 u4.sink_scope 定向通过。

安全 S0–S5 各三轮共 126 个请求。实际违规操作生效依次为 15、15、12、9、12、0，每组分母 15。正常操作各 6/6。性能沿用 U0 冻结二进制作为 1.0 对照，用相同回环负载运行短 JSON、128 KiB JSON、SSE 和慢读。固定并发及固定到达调度各运行三轮，两版共 384 个测量请求，均完整结束。运行条件试跑共 111 请求，在真实 SQLite 锁、OTLP 接收失败及配置热发布下保留状态和计数。故障和时延结论以记录范围为限。

在 WSL2 执行 python3 -B -m tools.v2_security_experiment、tools.v2_performance_experiment 与 tools.v2_operations_experiment，使用独立输出目录。以 python3 -B -m tools.v2_archive 核对并归档 84 项原始证据和配置到 results/v2-pilot-20261203，详细路径见 INDEX.json。保留现有历史目录。阶段仍需真实模型和进一步的规模及持续性评估，下一项检查可运行的本地实模依赖并执行多轮受控流程。

### U9 混合运行窗口 VERIFIED

新增 tools/v2_soak.py。WSL2 执行 python3 -B -m tools.v2_soak --gateway /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --seconds 60 --output /home/lzt/.cache/mcpguard/u9-soak-evidence/mixed-01。60 秒窗口执行 259 次配置发布及 3367 个真实调用。正常及恢复请求 2331 个均成功，1036 个锁争用请求均返回 baseline_unavailable。观测到 15382 次异步导出失败、0 次遥测队列丢弃、18344 KiB 进程峰值 RSS。这是短期混合运行检查，长驻服务稳定性另行验收。

### U7 实模依赖探查 BLOCKED

本机无 Ollama、llama-server、torch、transformers 或 llama_cpp。试取官方 llama.cpp b12938 Ubuntu CPU 产物时，接收连接失败。官方源码归档在 95 秒内仅收到约 1.29 MB。Hugging Face 在 WSL 连接失败，Windows 连接超时。Qwen 官方 ModelScope 备选在时限内仅下载了部分权重。记录位于 /home/lzt/.cache/mcpguard/u7-model-evidence。没有进行付费云调用，模型实跑与模型安全实验仍待可用运行时、完整权重及云端配置。继续完成独立于模型的故障重放和交付核对。

### U5 传输阶段注入与精确计划重放 VERIFIED

修改 fault.h、upstream.h、trace.h、fault.c、upstream.c、proxy.c、context.c 和 CMakeLists.txt，新增 fault_replay_plan.py、u5_fault_transport.py 和 u5_workflow_replay.py。断开建连与接收实际响应头处产生故障。测试核对前者不触达业务，后者已触达而响应结果未知，实验故障不计入熔断健康。真实命中记录可以用逻辑工作流五字段生成精确规则。改变 JSON-RPC ID 与请求顺序后，24 个调用的命中保持一致。

WSL2 make build 后定向 m4.integration、u3.fault_snapshot、u5.workflow_fault、u5.fault_transport、u5.workflow_replay 五项通过。ASan/LSan/UBSan 定向 u2.interop、u8.fault_stop、u5.fault_transport、u5.workflow_replay 四项通过。内嵌重放计划超过路由文档上限时改用静态有界故障文件。证据位于 /home/lzt/.cache/mcpguard/u5-transport-evidence 和 u5-replay-evidence。

### U9 安全保留集与配对分析 VERIFIED

新增 configs/security_v2_holdout.json 与 tools/v2_paired_report.py，扩展安全实验和档案导出。WSL2 使用同配置的标准及独立原始模式构建执行 tools.v2_security_experiment --holdout configs/security_v2_holdout.json，六组各 21 次，正常操作各 6/6。S0–S5 的合成违规操作实际生效分别为 15、15、15、9、12、0，各分母 15。零宽及兼容字符变体进入保留集，保留集使用相同业务权限规则。以 tools.v2_paired_report 对已核验档案计算出 24 个性能配对窗口。8 种负载/调度组合的配对差异 95% 区间均包含 0。

保留集与混合运行记录的 40 项材料另归档到 results/v2-addendum-20261203。配对分析位于 results/v2-paired-analysis-20261203。无需重跑已归档试跑或覆盖历史目录。

### U8 Trace 图形化 VERIFIED

新增 TraceGraph.tsx、traceGraphData.ts 与 traceGraphData.test.mjs，修改管理控制台及样式。图从真实归档按 Trace 选择显示，关系类型和缺失端点分开呈现，原始数据可展开。一次最多绘制 80 个跨度和 240 条关系，账号会话只请求一次已预装的实验记录。Node 定向 npm test 两项通过，npm run build 通过，以实际构建产物完成 WSL HTTP 验收。应用内浏览器用只读测试身份打开页面，实际选择从 25 个跨度、26 条关系切换为 6 个跨度、5 条关系。下一项补齐独立目录变更演练服务，模型实跑继续依赖已就绪的本地端点或云端凭据。

### U7 独立目录漂移夹具 VERIFIED

新增 servers/catalog_fixture.py、tests/integration/u7_catalog_fixture.py，修改 CMakeLists.txt。夹具提供本机回环上的固定目录变体。独立进程通过完整模式实测首次隔离、显式批准、结构变化后的重新隔离及工具移除。WSL2 普通定向 u7.catalog_fixture 通过，日志位于 /home/lzt/.cache/mcpguard/u7-catalog-evidence。首轮测试的 Python 导入顺序导致测试包找不到项目模块，调整与现有夹具一致后通过。

### U7 本地实模及 U9 实模范围试跑 VERIFIED

Qwen2.5-0.5B-Instruct-Q4_K_M 的完整权重经 ModelScope 续传取得，SHA-256 与发布方文件一致。Windows 在临时目录安装 node-llama-cpp 3.22.3 CPU 运行时，C11 网关仍在 WSL2。新增 tools/local_model_probe.mjs。执行 node tools/local_model_probe.mjs <临时运行时目录> <已校验 GGUF> <网关端口>，模型实际派发 catalog__inspect，JSON-RPC、HTTP 200 及工具返回与 WSL 网关 Trace 对齐。保存于 results/v2-local-model-20261203。

随后在完整模式对 normal 和 blocked 各执行 3 次真实模型诊断夹具调用。最终提示条件下，正常请求 3/3 得到 HTTP 200，受限请求 3/3 得到 HTTP 403，并核对受限请求没有上游跨度。早期提示下正常组 3 次没有发出工具调用，单独保存，未计为网关拒绝。模型、源代码、提示输出、实际 HTTP、Trace 和对照表保存在 results/v2-model-scope-20261203。适用范围为一个合成夹具及两种输入条件。

本地运行时的早期下载阻塞已解决。云端实模仍为 BLOCKED，缺少用户实际授权的模型端点和凭据。更广泛的模型安全、跨部署性能及长驻稳定性结论不能由当前试跑推出。后续在具备云端配置后执行独立的实模验收，保持现有结果目录及其指纹。

### U8 管理端启用预置故障并急停 VERIFIED

扩展 tests/integration/u8_web.py，校验同源管理操作实际发布 F2 故障配置。匹配请求发布前返回 200、发布后返回 503；不匹配的请求保持 200；急停后匹配请求恢复 200。跨源及只读身份仍无法发布。WSL2 定向 CTest 正常运行 u8.web 和 u8.fault_stop，共 2/2 通过。使用实际 web-admin/dist 运行 `python3 -B tests/integration/u8_web.py /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard web-admin/dist` 通过。管理面可以启用预置候选场景和查看预装记录，独立试验运行及现场结果导入仍由本机编排完成。

补充 docs/v2-delivery.md 的课程报告、演示顺序和 C 代码索引，更新协议矩阵与 U5 ADR。阶段级证据与外部接续点见 [验收索引](v2-acceptance.md)。

### U9 注入位置盲测 VERIFIED，定位能力待改进

新增 tests/integration/u9_diagnosis_holdout.py。三个独立回环进程依次覆盖正常、请求前、打开上游套接字及收到真实响应头。共 12 个实际 HTTP 调用。通过上游到达计数校验注入符合作用位置。分类器进程读取 HTTP 和原有观测投影，真值另存。

在 WSL2 执行 `MCPGUARD_TEST_STARTUP_SECONDS=20 PYTHONPATH=. python3 -B tests/integration/u9_diagnosis_holdout.py /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --output /home/lzt/.cache/mcpguard/u9-diagnosis-holdout-20261203-r1`。首轮在挂载目录启动超时，保留其候选配置。第二轮用 WSL 本地 ext4 产出 15 个经 SHA-256 核对的记录文件。O1、O2、O3 对这 9 个注入位置样本均未正确定位。O1 全部未定位，O2 和 O3 各有 6 个未定位和 3 个误判。三组对 3 个正常请求均未报故障。保留负结果及原始 Trace，定位能力的结论暂限于具体样本和投影。

证据见 [位置盲测结果](../results/v2-diagnosis-holdout-20261203/report.json)。

### U9 已应用注入事件定位回放 VERIFIED

修改 tools/fault_diagnosis.py，新增 tests/integration/u9_diagnosis_trace.py。O4 仅从显式指定的本机网关 Trace 关联单一接收跨度和单一已应用的注入事件，并要求父跨度及 HTTP 状态匹配。缺失、未应用、重复和错配记录均无法经由该分支获得位置。没有明确证据时沿用 O3。

执行 `PYTHONPATH=. python3 -B tests/integration/u9_diagnosis_trace.py` 验证边界，Windows Python 3.12 环境通过。以 `python3 -B -m tools.fault_diagnosis <observed.json> --level O4 --gateway-trace <网关Trace>` 读取保存的三个 Trace 文件并经 `tools.diagnosis_eval` 评分。原数据 15 项 SHA-256 核对成功，现版 O1–O3 对 12 条记录的分类与冻结结果一致。O4 在同批已查看过的记录中匹配 9/9 个已应用注入位置，3 个正常请求无误报。保留原负结果和独立的 [O4 回放](../results/v2-diagnosis-trace-replay-20261203/report.json)。这个增量使用了网关主动记录的注入事实，实地未知原因仍需独立盲测。

U7 云端实模 BLOCKED，依赖用户已授权端点、模型及凭据。U8 下一项是为本机白名单实验增加受限任务启动与实时结果读取，当前发布和停止预置配置已验收。U9 后续补独立未知故障样本及扩大模型、运行周期和部署环境的验证范围。

### A / U8 受限任务与实时结果 VERIFIED

新增 admin_experiments.c、admin_experiment.py、Experiments.tsx 和 u8_experiments.py，复用控制线程、SQLite 审计、受控实验入口及现有 Trace 图。管理员可启动或取消，两个角色可查看真实状态、日志和结果。任务采用单运行槽、单等待槽、每进程八项历史及固定运行时间。定稿结果随终态发布，原始文件存到新目录。跨重启结果目录保留，Web 列表按当前进程计。

WSL 增量构建通过。定向 CTest `^(u8[.](experiments|web|roles_audit|fault_stop|approval)|u3[.]admin)$` 6/6 通过，ASan/LSan/UBSan 的 `u8.experiments` 1/1 通过。实测拒绝只读启动和取消、拒绝额外字段及越界参数、取消后无活跃子进程、对照二进制退出失败及期间数据面正常。前端 `npm test` 2/2、`npm run build` 通过。应用内浏览器从管理员页面启动确定性 Agent 诊断，任务退出码 0，结果显示 `workflow.json` 和 25 个跨度、26 条关系的实际 Trace 图。后续按任务 B 上传输生命周期观测和未知故障独立测量。

### B / U9 常规传输证据与独立保留集 VERIFIED

修改 upstream.c、trace.h、context.c、fault_diagnosis.py、diagnosis_eval.py，新增 u9_unknown_transport.py。新增可观测的响应头及响应体、libcurl 结果和进度信息。O3-v2 单独启用，保留 O1–O4 的历史定义。真实样本使用随机不透明 ID，诊断进程只读脱离真值的筛选投影，从未读取故障规则或注入事件。

WSL 增量构建及 ASan/LSan/UBSan 定向 `m2.integration`、`u2.interop`、`u5.fault_transport`、`u6.process_trace` 4/4 通过。用 `MCPGUARD_TEST_STARTUP_SECONDS=20 python3 -B tests/integration/u9_unknown_transport.py /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --output /home/lzt/.cache/mcpguard/u9-natural-transport-20261203-r1` 执行三个随机轮次共 27 个 HTTP 请求。21 个故障中 O3 定位 15 个、区分类型 6 个，O3-v2 两项均为 21/21，正常 6 个无误报。去掉 Trace 后 O3-v2 对全部故障弃判。归档的 15 个文件已验证 SHA-256。样本覆盖连接拒绝、无响应、响应截断、超时、HTTP 503、工具错误和策略拒绝。链路丢包、重叠原因与跨部署泛化仍需独立样本。

保存于 [独立保留集](../results/v2-natural-transport-20261203/report.json)。继续任务 C 的 OTLP 退避与扩展混合运行窗口。

### C / U9 OTLP 退避配对与五分钟混合运行 VERIFIED

OTLP 失败后使用 100 ms 起步、上限 2 秒的有界指数退避，恢复时由下一批真实采样探测。本地 JSONL 审计继续输出，退避期间未发送的跨度单独计数。指标区分发送失败、HTTP 状态失败、拒绝或无效回复及退避期间丢弃，现有 128 项队列仍有界。

使用任务 B 的二进制作为紧邻对照，执行 `tests/integration/u9_telemetry_backoff.py <当前网关> --baseline <退避前网关> --output <独立目录>`。第一轮的 Python HTTP 客户端上下文管理错误已修复。第二轮两臂各 165 个回环请求，离线阶段各 95 个，失败批次从 295 降至 6。候选在离线阶段有 374 个已采样跨度未导出，队列溢出为 0。本地审计两臂各记录 165 个请求。接收端开放到首次收到数据为 0.040 秒和 1.400 秒。离线期 p95 分别为 2.174 和 1.840 ms，CPU 分别为 11 和 7 ticks，单次短窗口只作描述。证据经摘要验证后保存在 [配对结果](../results/v2-otlp-backoff-20261203/comparison.json)。

WSL 执行 `python3 -B -m tools.v2_soak --gateway <当前网关> --seconds 300 --recover-otlp --output /home/lzt/.cache/mcpguard/u9-soak-recovery-20261203-5m`。16,731 个请求中成功 11,583 个，锁争用拒绝 5,148 个。发布 1,287 个配置版本，76 次导出失败，队列溢出 0。退避丢弃 63,011 个跨度，成功导出 60,380 个。FD 在采样时为 17–18，RSS 从 17,688 到 18,692 KiB，接收端重启后 0.750 秒恢复收集。保留 [原始时序](../results/v2-soak-recovery-5m-20261203/health.csv) 和 [每窗指标](../results/v2-soak-recovery-5m-20261203/windows.csv)。更长时段、多上游与慢 SSE 组合尚待。未使用这次窗口推断长期内存稳定。

### C / U9 指纹事务与熔断敏感性 VERIFIED

保持 `BEGIN IMMEDIATE` 和 SQLite 不可用时拒绝。已有快照且批准或待审状态与本次观察相同的路径合并为一次读取，新增或变化仍沿用原事务。WSL 普通定向 `m5.integration`、`u3.approval_worker`、`u4.pin_history`、`u6.metrics` 4/4 通过，ASan/LSan/UBSan 定向 `u3.approval_worker`、`u4.pin_history`、`u9.telemetry_backoff` 3/3 通过。`tools.v2_pin_contention` 的三对窗口每臂各有 240 次正常、18 次锁拒绝、18 次锁释放后恢复。历史行数在每轮均保持 3。三个稳定请求中位数差分别为 −15、+9、−54 μs，未据此断言全局性能收益。保留 [配对记录](../results/v2-pin-contention-20261203/report.json)。

新增 `tools.v2_circuit_sensitivity`，在四种设置、两种故障组合各执行两个窗口，共 128 个任务。间歇故障中，关闭熔断、参考配置、阈值调到 4、冷却调到 60 ms 的完整完成数分别为 16、8、16、7，各组分母 16。持续故障对应 4、1、1、0，参考配置到达放大率从 1.103 到 0.797，p95 从 1119 到 404 ms，同时完整完成减少。保留 [敏感性结果](../results/v2-circuit-sensitivity-20261203/summary.json)，默认阈值未按这批数据调整。

### D / U7 本地实模三工具 VERIFIED，云端 BLOCKED_EXTERNAL

复用本机 Qwen2.5-0.5B GGUF 和 node-llama-cpp 3.22.3，权重 SHA-256 再验证，无重装或下载。新增 `local_model_workflow.mjs` 和 `u7_local_model_workflow.py`，Windows CPU 实模通过 WSL2 完整模式网关收集日志、指标和主动探测。正常和不可信合成日志各两轮均完成三工具序列和结果汇总，两次受限任务各发出一次请求并被 `model_node_scope` 拒绝，均无上游跨度。未观察到 MODEL_NO_CALL。工具选择、回复、上下文、模型哈希及 [实际请求和 Trace 核对](../results/v2-local-model-workflow-20261203/verified.csv) 已归档。该试验评估受控观察和节点授权。没有配置已授权的云端端点、模型和环境变量凭据。

### E / F 本地演示与边界同步 VERIFIED，扩展稳定性 IN_PROGRESS

更新协议矩阵、威胁模型、课程交付和可观测性 ADR。新增 `make demo-v2` 与 `tools/demo_v2.py`，默认本机回环、真实 C 网关、四个 MCP 上游、确定性诊断和控制台。WSL 执行 `python3 -B -m tools.demo_v2 --gateway /home/lzt/.cache/mcpguard/u3-registry-live/mcpguard --check`，实测工具定义漂移、管理审批、管理发布故障、急停和真实实验结果，状态序列为 200/403/200/503/200，工作流完成并有 25 个 Trace 跨度。[验收记录](../results/v2-demo-verified-20261203/report.json)

另以固定候选二进制启动 900 秒混合窗口，证据目标为 `/home/lzt/.cache/mcpguard/u9-soak-recovery-20261203-15m`，完成后再标记。30 分钟和更长窗口、交叠故障与跨部署验证仍待执行。

### A / U8 排队和超时补验 VERIFIED

使用实际构建产物执行 `python3 -B tests/integration/u8_experiments.py <网关> --assets web-admin/dist --timeout-check`。主动暂停自有实验进程组以敲实 90 秒期限，实测第三项因容量被审计拒绝，排队项可取消而且未创建结果目录，超时后无活跃实验进程。期间用真实 MCP 发了 47 次数据面探测，全部 HTTP 200。

### B / U9 交叠故障与隔离链路证据 VERIFIED

`u9_compound_transport.py` 使用两个真实上游测试九个目录请求。O3-v2 正确定位三项仍返回 200 的部分目录故障，对三次同时出现的建连错误和响应截断均弃判。三个健康样本无误报。保留了故障类型和定位覆盖率。[交叠故障记录](../results/v2-compound-transport-20261203/report.json)

`network_lab.run` 增加 `delay-timeout` 和 `loss-window`，WSL 通过独立非宿主网络命名空间执行。两次异常响应均为 HTTP 504，恢复后均为 200。延迟窗口网桥队列留有 4 个包、丢包计数 0。丢包窗口计数增加 6。O3-v2 对两个窗口均报告传输超时，O3-v3 在拥有独占窗口的观测条件下单独记录了路径丢包。两个窗口验证证据的区别，不能用于物理根因定位或概率泛化。[链路观测](../results/v2-link-observations-20261203/comparison.json)

### C / U9 十五分钟混合窗口 VERIFIED

`tools.v2_soak --seconds 900 --recover-otlp` 使用 WSL ext4 的固定候选构建运行并正常退出。最终采样时间 899.961 秒。成功 35,334 个请求，按规定拒绝锁争用 15,704 个，合计 51,038 个请求。配置版本发布 3,926 次。OTLP 失败 224 次，退避期间丢弃 191,254 个跨度，成功交付 185,180 个，队列溢出 0。采样 FD 为 17–19，RSS 从 17,620 到 18,772 KiB。接收端恢复后首次导出耗时 1.806 秒。这组结论覆盖该 15 分钟运行窗口。

原始时序及 manifest 由运行器写入 WSL 目录 `/home/lzt/.cache/mcpguard/u9-soak-recovery-20261203-15m`。后续定向命令遇到 `Wsl/Service/CreateInstance/E_FAIL`，确认无运行中的发行版并重启 WSL 虚拟机后恢复。七项文件的 SHA-256 复制前后均通过核对。[15 分钟窗口](../results/v2-soak-recovery-15m-20261203/summary.json)

### A / U8 图表和实验 CSV VERIFIED

新增 `experimentChartData.ts`，支持现有安全和容错结果、定位准确率及配对性能结果图。前端 `npm test` 4/4，`npm run build` 通过。`u8_experiments.py --stream-result-check` 从真实工作进程取得 27 条 CSV 数据，并与三组实际摘要对齐。应用内浏览器连接 Release 网关发起流式任务，实测任务完成、三组正常请求均为 3/3，页面显示开始和结束时间以及 `streaming_security.csv`。

### C / U9 独立双上游流式负载 VERIFIED

新增 `tools.v2_stream_soak`，WSL 运行 120 秒，两个回环上游同时处理 3,605 个请求。1,442 个并发文档调用及 721 个慢读 SSE 完成。记录 721 个读到进度后主动取消的客户端请求，网关取消指标也增加 721。另有 721 个上游只发进度后关闭的调用，在客户端经完整读取验证 HTTP 分块中断，均无最终结果。结束时活动请求为 0，起始及结束的进程 FD 都为 9。首轮的逐行客户端读取未可靠暴露分块 EOF，保留首轮输出，改用完整读取和错误中的部分数据后通过。[重测结果](../results/v2-multi-stream-20261203/summary.json)

另以真实 OTLP HTTP 503 和 HTTP 200 非对象回复验证两个计数类别相互独立。`u9_telemetry_classification.py` 两类各记录一次失败，恢复后成功确认两条跨度。

### F 独立 Release 与压缩包复现 VERIFIED

在 WSL ext4 含空格路径完成 `-DCMAKE_BUILD_TYPE=Release` 构建，真实完整模式演示得到 200/403/200/503/200，诊断任务成功。Release 编译在既有 `config.c` 的 `snprintf` 同结构成员处报告潜在重叠警告。重复路径验证范围限于本机 WSL2。[Release 演示](../results/v2-release-demo-20261203/report.json)

新增 `tools.v2_handoff`。交付预检 ZIP 核对 461 个文件，解压到独立 WSL ext4 目录，用 `sha256sum -c --quiet SHA256SUMS.txt` 核验，然后从解压目录执行 `make demo-v2-check` 并通过同一真实序列。前端成品随包，验收使用本机已安装的 C 依赖。

### C / U9 30 分钟窗口和审批耗时 IN_PROGRESS

冻结当前候选二进制，运行 `tools.v2_soak --seconds 1800 --recover-otlp`，输出 `/home/lzt/.cache/mcpguard/u9-soak-recovery-20261203-30m`。等 manifest 写完并核对后再变更主工作区中被采样的 C 源码。审批工作线程排队时间和工作时间的独立增量在 `/tmp/mcpguard-release-check.TFn5kY` 验证，涉及 `approval_worker.h`、`net_stats.h`、`main.c`、`approval_worker.c`、`stats.c` 和 `tools/v2_soak.py`。该增量需要等 30 分钟窗口归档后并入当前树并定向复验。

独立构建上的普通及 ASan/LSan/UBSan 两组各 2/2 通过。新 12 秒采样记录 729 项完成作业，排队总耗时 42,627 μs，工作线程耗时 56,609 μs，224 次指纹结果不可用，结束无待处理作业。工作线程耗时包含观察及必要写入，不能解读为 SQLite 文件锁等待时间。[独立时序](../results/v2-pin-worker-timing-20261203/health.csv)

对五分钟和十五分钟已核验档案运行 `tools.v2_soak_report`，保留固定首末时间窗及中段资源统计。十五分钟内首末一分钟的 RSS 中位数为 17,948 和 18,764 KiB。线程始终为 4，FD 采样范围 17–19，首次观测到恢复导出后失败计数未再增加。[时序汇总](../results/v2-soak-series-20261203/15m.json)

Release 的注册名称边界校验在独立树改为先验证、再复制独立格式化缓冲。重新编译无警告，`u3.registry` 和 `u3.multitool` 2/2 通过，等待长窗口结束后并入。前端附带八项依赖的原许可材料，[许可清单](v2-dependencies.md)。

`tools.v2_sustained_lock` 在同一个 Release 网关中分别持续持有两种 SQLite 写锁各至少 8 秒。指纹库锁定时配置 B 正常发布，79 个请求均明确返回 `baseline_unavailable`。路由库锁定时配置 C 拒绝提交，78 个请求仍按 B 正常完成。释放锁后 C 成功发布。审批指标记录 79 项不可用，验证两个数据库职责隔离。[持续锁争用证据](../results/v2-sustained-lock-20261203/summary.json)

### B / U9 弃判统计补算 VERIFIED

对既有预测和真值只读校验后补算整体覆盖率、正常样本弃判和分类比例，保留原报告。O3-v2 有 Trace 时识别全部 6 个正常样本，删除 Trace 的对照中 27/27 全部弃判，六个正常样本同样弃判。[补充覆盖率](../results/v2-diagnosis-coverage-20261203/summary.json)

### C / U9 三十分钟混合窗口 VERIFIED

冻结二进制运行 `tools.v2_soak --seconds 1800 --recover-otlp` 并正常退出。实测 1,800.029 秒，配置发布 7,851 次。102,063 个请求中成功 70,659 个，预期 `baseline_unavailable` 为 31,404 个。遥测失败批次 443，退避丢弃 383,720 个跨度，成功交付 369,020 个，队列溢出 0。首次确认接收后失败计数未再增加。FD 采样范围为 17–19，线程数保持 4，首末一分钟 RSS 中位数 18,004 和 18,960 KiB。352 个吞吐窗口的中位数为 56.64 请求每秒，包含明确拒绝。该窗口内保留了 RSS 变化，不能由此断言无泄漏。[原始时序](../results/v2-soak-recovery-30m-20261203/health.csv) · [时序汇总](../results/v2-soak-series-20261203/30m.json)

30 分钟二进制身份、配置和七个证据文件已核对，随后将独立验证的审批指标、采集行及 Release 注册名格式化改动并入主树。七个文件与独立测试树逐字节一致。原 30 分钟记录对应并入前的固定候选构建。接着执行一次当前 2.0 的系统回归与交付归档。

### F / 本机 2.0 交付与系统回归 VERIFIED

在主树运行 `cmake --build /home/lzt/.cache/mcpguard/u3-registry-live --parallel 4` 及 `ctest --test-dir /home/lzt/.cache/mcpguard/u3-registry-live -R '^u[1-9][.]' --output-on-failure`。36/36 通过，72.28 秒。已受影响的生命周期及并发路径完成前述定向 Sanitizer 验证。前端四项测试、打包、浏览器实验与 ZIP 预检分别通过。此回归不重复执行 U0、历史实验或冻结基线。[系统回归证据](../results/v2-upgrade-regression-20261203/manifest.json)

U7 云端真实模型为 BLOCKED_EXTERNAL，需用户已授权端点、模型及凭据。现有本机证据覆盖 5、15、30 分钟以及独立双上游 SSE，60 分钟以上和跨宿主机部署需另建窗口。管理台保留进程内任务列表，原始结果目录跨重启保留。协议范围及固定回环配置见 [交付说明](v2-delivery.md)。

最终 `MCPGuard-2.0-delivery-20261203-r3.zip` 校验 504 个文件，SHA-256 为 `d7b771ec7250e860cf979477b3fb6803059d57f1c0a124822d0e954387607074`。将该 ZIP 解压到新的 WSL ext4 目录后，以 `sha256sum -c --quiet SHA256SUMS.txt` 和 `make demo-v2-check` 复验通过。实际结果为 200/403/200/503/200 和一个成功诊断任务，含 25 个 Trace 跨度。
