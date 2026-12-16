# MCPGuard 长期研发记录

## 2026-12-13 L0.1、L0.3 长窗口 RUNNING_EXPERIMENT

读取主任务书后沿用最新恢复批次。四小时运行的 WSL 进程链为监督 273、超时包装 354、负载 355、网关 360，实际 `/proc/360/exe` 摘要为 `5d25390a58a0e4fb453083cfdf9e9dfc56c5c28a97261380f964c5f30fd4e631`。检查点在先前的 109,440 次投放后继续增长至 211,680 次。总计划为 2,073,600 次，取消与正常 SSE 共同投放。八小时监督 34675 在同一排他锁上等待，计划 156/s 共 4,492,800 次，须先通过四小时验收及新速率短试跑。WSL ext4 和宿主机数据盘可用空间分别约 785 GiB 和 1.2 TiB。原中断批次的 714,222 条结果独立保留。 [恢复检查点](../results/v23-s11-cancel-4h-20261213-r2/checkpoint.json) · [首轮中断证据](../results/v23-s11-cancel-4h-interruption-analysis-20261213/verified-prefix.json) · [八小时监督](../results/v23-s11-cancel-8h-supervisor-20261213/run.sh)

L0.2 IN_PROGRESS。新增独立语义验收版本。对历史数据记录可核查项目和缺失观测，使用新回环请求验证响应、取消与释放。L0.4 正式门禁依赖长窗和完整安全组合终态。L1–L3 的开发实验使用独立构建与输出。Docker Compose、独立第二台 Linux 主机和授权云模型继承 BLOCKED_EXTERNAL。

## L0.2 新增逐请求验收切片 VERIFIED

`src/net/stats.c` 新增请求上下文及已结束请求计数。独立版本 `tools/s11_semantic_acceptance.py` 以业务请求计划、HTTP 响应体、网关审计、采集端跨度、上游连接关闭记录和终态资源为输入。验证 JSON-RPC 版本、请求 ID 的值和类型、文档命中、加法结果、目录成员、流式进度与最终内容。取消关联取客户端实际接收的网关跨度、Trace ID、上游跨度和服务器收到的父跨度，逐请求核实首个事件后的连接关闭、上游停止和网关终态。

基于四小时冻结源码的独立副本，仅增加两项 C 指标，分别用 `cmake --build <build> --target mcpguard -j 1` 构建 Release 与 ASan/UBSan。两种构建各接收 10 次真实请求，8 次业务完成，2 次主动取消均匹配上游关闭，42 条唯一跨度匹配本机审计和采集端。13 项终态资源量归零，FD 从 13 到 14，在预先指定的 +1 范围内。执行 `python3 tests/integration/l0_semantic_lifecycle.py <gateway> --output <new-dir>`，随后用 `python3 tools/s11_semantic_acceptance.py <new-dir>` 独立复核。六种重新计算过文件摘要的错误副本均被拒绝。初次负例测试的报错字符串匹配有误，修正后通过。三项独立线协议负例也通过。[Release](../results/l0-semantic-Release-20261213-r2/manifest.json) · [ASan/UBSan](../results/l0-semantic-Debug-20261213-r2/manifest.json) · [验证日志](../results/l0-semantic-build-20261213/Debug-r2.log)

此证明适用于新的受控请求。历史 30、60 分钟运行缺少独立复核报文、SSE 最终内容、逐请求取消配对及初始 FD 的必要数据，保留原统计范围。当前四小时和已排队的八小时也按原冻结程序执行。[30 分钟可核对范围](../results/l0-semantic-build-20261213/v23-s11-30m-20261212-r2-scope.json) · [60 分钟可核对范围](../results/l0-semantic-build-20261213/v23-s11-stream-60m-20261212-scope.json)

## L0.3 完整安全组合短窗 VERIFIED

真实网关开启完整安全模式，两个主体看到不同工具。在 SSE 活动时持有 SQLite 审批写锁，拒绝请求没有到达业务上游。另验证 MRTR 越权、单次续接、重复与撤销、慢读流式调用、主动断开、上游 504、热更新撤销旧凭据、订阅结束与其他主体收到目录通知。采集端经历拒收和恢复，每次运行入库 100 个跨度，70 个确认，5 次失败批次涵盖另外 30 个。终态资源检查全部通过。首次使用旧冻结程序时缺少上下文指标，随后使用 L0.2 两份独立构建完成验证。 [Release](../results/l0-full-window-20261213-r2/manifest.json) · [ASan/UBSan](../results/l0-full-window-asan-20261213-r2/manifest.json) · [运行命令](../results/l0-full-window-build-20261213/commands.md)

## L1.2–L1.3 负载框架 IN_PROGRESS，L2.2 分支准入本机切片 VERIFIED

`tests/integration/l1_capacity.py` 按同一种子生成到达时间、短时突发、请求类别与长尾服务时间。支持固定到达、阶梯负载和固定并发，分开计量计划投放、客户端漏发、网关准入、HTTP、JSON-RPC、业务正确、截止内完成和拒绝原因。`src/net/proxy.c` 按分支持有上游槽位，从获准到实际释放累计占用时间，包含有效期内的分页与审批；零占用时再汇总，避免把活动区间的部分占用当作完整统计。定向执行 `python3 tests/integration/l1_capacity.py <gateway> --rates 8 12 --burst 2 --tail-ms 25 --output <new-dir>`，两种调度均 20/20 个业务结果正确。双客户端固定并发小样本 8/8 完成。当前功能检查不估计饱和容量。[阶梯与突发](../results/l1-slots-Release-20261213/manifest.json) · [固定并发](../results/l1-capacity-closed-20261213/manifest.json)

`MCPGUARD_QUEUE_POLICY=branch` 允许目录只预订可用且不侵犯更早等待者顺序的上游。共享原队列和原请求截止时间，剩余分支沿用同一排队名额。真实验证分支释放、满全局槽位、并发目录共享顺序、排队超时和客户端断开、SQLite 审批迟到、跨页快照、主体与租户预算、热撤销与指纹隔离。相同计划的受控屏障实验中，慢工具释放前，disjoint 组的快工具仍排队，branch 组已完成快工具。两臂最终三份 RPC 回复相等，都有两次目录和两次工具派发。提前完成的目录分支可能在另一分支排队超时时产生无用工作，后续容量对照将统计这项成本。Release 与 ASan/UBSan 的五项集成测试均通过，覆盖 L0.2、分支交错、同工作量、遥测计量及控制重启。[屏障对照](../results/l2-same-work-20261213/report.json) · [分支交错](../results/l2-catalog-branches-20261213-r3/manifest.json) · [Release](../results/l1-slots-build-20261213/Release-test.log) · [ASan/UBSan](../results/l1-slots-build-20261213/Debug-test.log)

## L3.1–L3.4 容量与退化机理切片 VERIFIED

历史 60 分钟记录按生产队列满、入库前其余损失、入库后淘汰、确认及未确认五类闭合，分别为 24,163、1,402,199、62,145、130,576、2,024，合计 1,621,107。初始健康段每秒约有 140.61 个终态候选组，单组 20 ms 间隔的调度上界为每秒 50 次，实际尝试 31.88 次。新增 18 个阶段计数，实际验证序列化、入库、领取、重放、网络正文和部分确认。[容量模型](../results/l3-single-group-capacity-20261213/analysis.md) · [计量定义](../results/l3-stages-build-20261213-r2/measurement.md)

SQLite 写入事务内复用行数和字节预算快照。满表拒写实验的六对重复中，宽度 4、16 的每 64 事务预算查询分别由 512、2048 次减至 128 次。中位耗时比约 0.414、0.653，各有一对反向结果，单组只有 3/6 对变快。另验收保存点、回滚、字节边界、当批新行保护和优先级淘汰。低优先级的微基准运行在有其他任务的同一宿主，真实 3.35/3.36 SQLite 环境仍缺。[方法](../results/l3-room-budget-20261213/method.md) · [Release](../results/l3-room-Release-20261213/manifest.json) · [ASan/UBSan](../results/l3-room-Debug-20261213/manifest.json)

固定同一份 20 组待发快照的对照中，全部接收时，八组合批将 HTTP 尝试从 20 次降至 3 次；固定前两批拒收时，单组与八组模式分别有 2 和 16 个组进入未知状态，已确认关键跨度分别为 12 和 0。首批聚集全部 6 个关键组解释了退化。两对反转顺序的实测一致。结论限定于固定拒收批次数条件。[对照和证据](../results/l3-wire-boundary-runner-20261213/analysis.md)

## L6.2–L6.4 控制代际和确认语义切片 VERIFIED

在事务提交后、Reactor 应用前暂停工作线程，复现了进程终止后重用已持久化票号 1。启动时恢复本机控制库的最大票号，实验历史仍可提高此值，重启后下一票号为 2。新增 `control_epoch` 标识进程代际、`control_pending` 标识实际有票号的在途操作，历史审计 `outcome_scope=sqlite_commit`。独立三实例回环试验验证丢失应答、顺序撤销、控制失联、错误 MRTR 路由和写许可迟到，只有写所有者执行两次不同获准操作。约 925 ms 的观测分歧窗口包含进程启动和隔离步骤。[原反例](../results/l6-commit-baseline-20261213/report.json) · [修复后 Release](../results/l6-receipt-pending-20261213/Release/manifest.json) · [修复后 ASan/UBSan](../results/l6-receipt-pending-20261213/Debug/manifest.json) · [私有三实例](../results/l6-three-Release-20261213/report.json) · [命令](../results/l6-three-build-20261213/commands.md)

管理页面使用 202 后取得的状态视图核对票号及控制代际，旧收据跨重启失效，按钮依据真实待处理标志判断。Node 定向测试 5/5，两组实际重启记录重放、TypeScript、独立 Vite 构建和经网关提供资源的 HTTP 检查通过。浏览器交互验收仍待执行。[Web 证据](../results/l6-control-web-20261213/manifest.json)

## L1.1、L1.2 和 L5.2 容量依据与低负载功能验证

历史 144/s 计划的慢请求占 40%，每次等待 80 ms，名义需求 4.608 槽秒/秒，慢路由仅有一个槽。若要原比例全部完成，忽略额外开销的乐观上界为 31.25/s。选择性接纳改变了成功类别构成，历史约 45 次 HTTP 200/s 只描述该配置的实际混合输出。[可复核运算](../results/l1-capacity-model-20261213/analysis.md)

两种策略使用相同计划，开启完整安全、两主体、两个订阅和独立 SSE 生产与读取节奏。最初夹具逐对象比较通知参数，错拒了网关添加的信任标识。改为分别核对进度、令牌和不可信标记。执行 `tests/integration/l1_capacity.py <gateway> --rates 10 --mix fast catalog slow cancel stream --producer-ms 12 --consumer-ms 18 --full --subscriptions --require-complete`。Release 和 Debug 均得到每臂 10 次 HTTP 200，8 次业务完成与 2 次主动取消，12 次槽位获取及 20 次上游派发。低负载下业务完成数相等。正式饱和曲线需要独立性能窗口。[Release](../results/l1-scoped-wiring-20261213-r2/Release/manifest.json) · [ASan/UBSan](../results/l1-scoped-wiring-20261213-r2/Debug/manifest.json)

## L3.4 关键组单发候选 VERIFIED

设置 `MCPGUARD_OTLP_SPOOL_WIRE_POLICY=critical-single` 并允许至多八组合批后，关键组独立领取，普通组沿用现有合批额度。以同一份 20 组待发库副本、相同额度和固定前两批拒收做反转顺序配对。关键组单发候选与一次一组均确认 12 个关键跨度、18 个组，HTTP 尝试从 20 次降到 8 次，正文从 24,140 降至 22,124 字节。固定八组模式只需 3 次尝试，关键跨度确认数为 0。无重复，三项受影响回归在 Release 与 ASan/UBSan 均通过。本例的故障条件按批次序号给定，等待真实时间退避及在线队列对照。[预声明](../results/l3-critical-single-20261213/design.md) · [结果](../results/l3-critical-single-20261213/report.json) · [回归](../results/l3-critical-single-build-20261213/Debug-regression.log)

## L4.2–L4.5 字段保留开发集切片 VERIFIED

[相关工作矩阵](l4-related-work.md) 核对原论文、官方说明及可用代码，记录可复现范围。根据[预声明](l4-boundary-design.md)，可选 `MCPGUARD_OTLP_SPOOL_PROFILE=boundary` 按跨度职责筛选诊断字段。沿用 O7。开发集 24 个真实请求、96 个跨度，原诊断档与候选的完整 OTLP 正文为 54,984 和 44,778 字节，精确判对 18 和 24 次。按 24,576 字节离线正文前缀核算，分别保留 10、12 组，精确判对 6、12 次，正常误报均为 0。固定相同的前 10 组，移除上传字节字段后候选从 10 次降至 6 次。后续需在独立数据上验证，覆盖更多故障、真实网络预算及可用信息相同的对照。[Release](../results/l4-boundary-Release-20261213/manifest.json) · [Sanitizer](../results/l4-boundary-Debug-20261213/manifest.json) · [字段消融](../results/l4-boundary-ablation-20261213/report.json)

## L7.1–L7.2 有界状态模型与 L8.1 多路复用

目录生命周期模型枚举了一个目录、两个上游和一个已有占用者的 242 个状态与 427 条迁移。故意漏掉一次释放的负控制触发四步最短反例。有限模型与真实 C 回调、槽位指标和定向测试已对应。[模型范围](../results/l7-catalog-model-20261213/mapping.md) · [槽位核对](../results/l7-catalog-model-20261213/slot-check.json)

L8.1 并发隔离与复用 VERIFIED，150 ms 内对端复位假设 REJECTED_HYPOTHESIS。真实 h2 同连接上，流 5 客户端取消，网关活动传输从 2 降为 1，流 9 独立完成，流 13 随后复用成功。两个构建均在约 351 ms 后才看到服务端收到流 5 的 RST_STREAM，错误码为 5。FD 14→14，13 项资源终态归零。网关释放与对端观测是两个时点，尚未证明其因果机制。[独立记录及官方参考](../results/l8-h2-transport-build-20261213/observations.md)

## 监督链、集成验证与待执行窗口

现有 `tools/long_window_status.py --observe-seconds 12` 只读检查 WSL 启动标识、进程父子关系、参数、实际网关哈希和检查点增长。八小时监督仍在等待四小时终态，检查时四小时投放数从 750,240 增至 751,680。状态检查支持两种监督退出文件；终态回执还需独立验收。[运行中观测](../results/l0-supervision-20261213/status.json) · [负例](../results/l0-supervision-20261213/negative.log)

L1.4 / L2.5 已冻结等工作量对照输入，正式测量 DEFERRED。等八小时监督退出且所需回执齐全，独立监督程序取得排他锁后执行。速率探索、六对主窗口及预算和全安全敏感性分析已有预声明和固定种子。运行目录在结果树 `l1-paired-capacity-20261213`，监督目录为 `l1-paired-supervisor-20261213`。已通过两个判据单元测试与两种调度的短功能检查。负载生成器新增可配置持久化档位和受控延迟，完整安全小样本中两个目标请求均命中故障，90 个跨度入库并交付。[预声明](l1-paired-design.md) · [监督程序](../results/l1-paired-supervisor-20261213/run.sh) · [配置检查](../results/l1-settings-20261213/Release/manifest.json)

L8.2 本地运行环境和新角色样本预检 VERIFIED。复用已核对的 Qwen2.5 权重，离线从 npm 缓存恢复原生 CPU 运行时。两网关合计六次错角色拒绝；脚本化声明检验了正确、目标错配、不可评分与审计错主体。模型权重尚未加载，真实模型效果待测，现有缓存缺少 Qwen3。[本机准备证明](../results/l8-local-assets-20261213/readiness.md) · [场景验证](../results/l8-claims-preflight-20261213/manifest.json)

研究工作区集成切片用 `ctest --test-dir <profile> --output-on-failure -R '^l[0-8][.]'`，两个构建各通过 13/13，覆盖当前已注册的语义、全安全、调度、遥测、生命周期、控制面与模型预检。随后补充的监督终态负例另行通过。正式 2.3 交付须在长窗口通过后对独立发布候选执行 L0.4 门禁。研究构建及历史实验各自保留摘要。[Release](../results/l0-l8-integrated-20261213/Release-test.log) · [ASan/UBSan](../results/l0-l8-integrated-20261213/Debug-test.log)

## L4.5–L4.7 验证集与 L5.2 群组用例

两份新种子的七策略验证集包含 336 条实际请求。按实测 POST 正文作 24,576 字节顺序前缀截取，候选 G 在两窗各精确判对 11/24，E 分别为 8/24、7/24。共同的 9 组证据去掉上传字节后，G 的结果与 E 相同。全量接收及相同跨度数条件下，关键跨度策略 B 各多判对 4 条。F 依赖额外约 60 KB 的本机审计。两种字节成本和全部策略都保留；完整保留集与真实限速仍需独立验证。[预声明和结果](../results/l4-comparison-plan-20261213/findings.md) · [135 项摘要复核](../results/l4-comparison-plan-20261213/recheck.json)

完整安全模式固定样本在两个构建各验证 25 项。14 个 HTTP 200 含 12 个业务或目录完成、1 个多轮输入要求、1 个受控业务失败。9 个 403、1 个 409 和 1 个 400 均与计划一致。上游收到 19 次预检、13 次业务调用，4 次获准合成写与账本确认一致。范围为定向语义与授权，正式容量实验另行计量。[预声明](../results/l5-paired-build-20261213/preregistration.json) · [Release](../results/l5-paired-Release-20261213/manifest.json) · [Sanitizer](../results/l5-paired-Debug-20261213/manifest.json)

探索性 E+ 给失败分支补入经 G 和 F 记录对齐的上传字节。24,576 字节前缀下 E+ 两窗各 9/24，G 两窗各 11/24。固定共同的 9 个请求，E+ 和 G 都判对 9 个。该补值是跨实验臂反事实，受限于可对齐的同计划记录。[补值条件和结果](../results/l4-upload-counterfactual-20261213/findings.md)

## L3.5 单在途异步导出 VERIFIED，宽负载验证仍在等待

首次受控迟答实验中，后续的 48 个跨度在 180 ms 时仍在生产队列。新增可选 `MCPGUARD_OTLP_SPOOL_EXPORT=async`。组装线程独占 SQLite，先提交领取事务，再把一个批次交给独立发送线程。发送线程只持有该批 JSON 与 libcurl 句柄，返回计数和应答类别，由组装线程更新账本、退避和指标。关闭先等在途结果，后回收线程、条件变量和数据库。独立度量在途组数，待处理总数包括这些组。原同步路径仍为默认。[屏障归因](../results/l3-export-barrier-design-20261213/findings.md)

Release 与 ASan/UBSan 均通过独立 13 组请求、首批约 300 ms 迟答、SIGTERM 停机、重启、部分确认和拒收退避。180 ms 处异步队列归零，SQLite 已有 13 组，同步组仍积压 48 个跨度。两臂最终分别交付 52 个唯一跨度。停机时一组 UNKNOWN，重启另两组各交付一次。另有 6 项受影响测试在两种构建均通过。GCC ThreadSanitizer 初次遇到进程地址映射问题，在隔离测试子进程中切换地址布局后完整用例通过；Helgrind 检出 80 种上下文，保持单列未通过。[Release](../results/l3-async-export-Release-20261213/manifest.json) · [Sanitizer](../results/l3-async-export-Debug-20261213/manifest.json) · [并发检测边界](../results/l3-async-concurrency-20261213/notes.md)

## L0.4 候选冻结及后续监督

独立 2.3 候选的 264 份输入在 ext4 核对，保留原有 85 个 CTest，再加独立证据、语义、组合与提交恢复共 5 项。首次装配发现漏列既有证据验证目标，扩大明确的增量清单后通过。候选 Release 二进制摘要为 `09d1d07d9df76cd960cf61c759728d294258e3d05a6cf3ade4a54dcc72f4a784`，定向预检 5/5。调度、遥测研究分支与原长窗使用各自二进制。正式门禁状态 DEFERRED。监督程序等前序资源窗口释放后再取互斥锁，检查四小时、八小时和全安全结果、冻结源与 Web 身份。条件具备后将独立复核长窗，执行正式构建、回归、SDK、部署及 SBOM 检查。正式交付仍需检视门禁终态并独立归档。[候选](../results/l0-release-inputs-20261213/inputs-r2.json) · [预检](../results/l0-release-inputs-20261213/preflight.log) · [监督](../results/l0-release-supervisor-20261213/run.sh)

## L3.6 异步持久化上限与过期交错 VERIFIED

新增 `tests/integration/l3_async_capacity.py`，执行 `python3 -B tests/integration/l3_async_capacity.py <gateway> --output <新目录>`。三行上限内，关键组只抢占待发普通组。在途组跨过一秒 TTL 后仍保留完整数据。64 KiB 主文件上限触发真实 SQLITE_FULL。Release 与 ASan/UBSan 分别持久化 11、12 组，各有一组未知，其余重启后全部确认，零重复。计入回滚日志的同刻峰值分别为 70,168 和 74,264 字节。两种构建在第一次看见失败时停止，投放数不同。后续的容量对照仍需固定投放与同资源预算。[结果和证据](../results/l3-async-capacity-design-20261213/findings.md)

L8.2 已启动同一用户的普通权限等待进程，只有 L1 终态和排他条件成立才会进入模型推理。[执行条件](../results/l8-role-supervisor-20261213/README.md) 与 [启动观测](../results/l8-role-supervisor-20261213/activation-observation.json)。L0.4 的后续候选装配补齐了新增回执测试所导入的 `tools/l0_release_gate.py`，在独立目录执行 `python3 -B tools/l0_release_candidate.py <新目录>` 和 `python3 -B -m unittest discover -s tests/unit -p 'l0_supervisor_test.py' -v`，两项均通过。[独立导入](../results/l0-assembly-import-20261213/import.log)。冻结 r2 及正在等待的门禁未改动。

## L4 双跳正文预算和 L7 写许可生命周期 VERIFIED

新增 C 档位 `MCPGUARD_OTLP_SPOOL_PROFILE=diagnostic-upload`，只对失败上游追加上传字节。已有 E、G 行为定向测试 `ctest -R '^(s8[.]diagnostic_spool|l4[.]boundary)$'` 在两个构建均通过 2/2。新档位完成两种构建预检。首个正式 A 臂等待确认不足，保留失败并修正夹具终态校验。三个新种子、8 种策略合计 480 条请求。每窗 24,576 字节中继转发上限下，G 汇总精确判对 37/60，E+ 为 31/60。等跨度和完整证据时两者持平，F 加上 158,456 字节本机审计后为 60/60。独立复算通过。[方法、证据及完整命令](../results/l4-metered-design-20261213/findings.md)

执行 `python3 -B tools/l7_ledger_model.py --evidence results`，单键写账本模型共 156 个状态、371 条迁移，三个负控制均触发反例。[C 映射及边界](../results/l7-ledger-model-20261213/mapping.md)。另在真实 SQL 已提交、Reactor 尚未收到许可时轮换凭据，用 `python3 -B tests/integration/l7_credential_handoff.py <gateway> <gate.so> --output <新目录>` 在 Release 与 ASan/UBSan 均验证旧请求 403、同键 409、新键仅一次写入及重启后终态 3 和 5。[屏障及证据](../results/l7-permit-handoff-build-20261213/commands.md)。下一步验证已知成功应答后终态落盘失败的恢复路径，推进 L2.4 同代际目录刷新。

## L2.4 目录刷新、L7.3 写回与 L4.6 SSE 样本 VERIFIED

`MCPGUARD_QUEUE_POLICY=branch-refresh` 为可选策略。只限制当前路由代际、非旧协议、已显式配置缓存且安全关闭的目录刷新。每条符合条件的路由同时至多一次刷新，等待者复用原有有界队列。只接受原有 public 和有效 TTL 结果，等待期间空闲槽仍能处理工具。公开冷读上游次数从 2 到 1，私有目录三次读均独立派发。取消、排队超时和换代均能恢复，完整安全模式两次读取和两次调用仍发出四次发现、两次业务。私有服务可能额外等待，默认策略保持。执行 `TMPDIR=/dev/shm python3 -B tests/integration/l2_catalog_refresh.py <gateway> --output <新目录>`。Release、ASan/UBSan 各 7 项通过，另各通过目录分支、同工作量与代际测试。首次 ext4 启动等待超时，随后修正测试重载指标未带凭据导致的 403。[旧行为](../results/l2-refresh-cold-20261213/report.json) · [Release](../results/l2-refresh-Release-20261213-r3/manifest.json) · [Debug](../results/l2-refresh-Debug-20261213-r3/manifest.json) · [构建及关联回归](../results/l2-refresh-build-20261213)

`tests/integration/l7_terminal_writeback.py` 在成功业务应答后阻塞终态更新，原许可保持 1，重启恢复未知 2，重放均返回 409，实际只执行一次。[真实写锁与复现命令](../results/l7-writeback-build-20261213/measurement.md)。新流式保留集用冻结 O7，E+ 与 G 在两个构建各精确判对 4/7，三个弃答分别为无最终事件的正常 HTTP 结束、主动取消和队列满。两个初始磁盘用例未排空，后续 tmpfs 结果仅作功能验收。[流式样本和弃答](../results/l4-stream-gaps-design-20261213/observations.md)

L0.1 仍为 RUNNING_EXPERIMENT。两个同属采集拒收时段的五分钟切片显示，后段 43,200 个计划索引中有 10,686 个因调度迟到、1,992 个因客户端容量漏发，61 个传输错误。并发工作转入内存文件系统，保留长窗原始失败及同机干扰限制。[逐索引诊断及解释](../results/l0-io-observation-20261213/observations.md)。

## L1.5 / L5.3 审批路径指令消融 VERIFIED

`src/security/approval_worker.c` 对实际传输的前缀清零，逐字段复制，保留填充字节的确定值。5 次完整安全工具调用的 Callgrind 指令计数从 4,674,757 到 4,519,267，预检和业务派发各五次，逐次记录相同。指令计数差为 3.33%，尚未证明吞吐或尾时延收益。首次 ext4 测试遇到启动超时。改用内存临时目录后 Release 与 ASan/UBSan 各 8/8，Memcheck 零错误，退出时仍可达 344 字节。[具体命令和证据](../results/l5-approval-prefix-design-20261213/findings.md)。下项为 L1.3 请求与上游阶段计时关联及 L2、L5 联合构建。

## L1.3 阶段计时、L2.4 换代、L4.7 代价和 L7.3 取消回调

联合构建与定向回归 VERIFIED。新增 `--phase-audit` 按请求关联客户端、网关、上游和安全检查。两构建各 20 次上游计时与真实派发逐一对应，两个满队列拒绝均无上游派发。L2、L5 和 L7 的联合构建各 4/4 通过。[命令与证据](../results/l1-phase-20261213/observations.md)。补充换代屏障，在新刷新未完成时让旧代际先释放，新等待者仍等待新刷新，两个构建均通过。[换代](../results/l2-refresh-generation-20261213/report.json)

L4.7 的 24 个点按窗比较。G 在两窗支配 E+，另一窗多用 27 字节第二跳流量，两个档位均在前沿。核对 231 个输入文件、7 个对照及反例。[复算](../results/l4-pareto-20261213/findings.md)

持续窗口未改动。60 秒采样获得 300 个主线程状态，网关 39 次等待 p9_client_rpc。隔离的满管道用例复现标准错误阻塞取消清理，候选将该非安全诊断改为退出时可写才汇总，保留实时计数和逐请求追踪。Release 和 ASan/UBSan 都在管道未释放时完成取消，独立指标可响应。首次关联回归的 FD 检查失败，另采集描述符发现新增一对管道。研究构建的语义证据 v2 校验冷启动、首用和最终目标，实测 12→14→14，保留旧证据判据。2.3 正式候选仍用冻结的 v1，门禁结果仍须独立检视。[反例、命令、验证边界](../results/l1-cancel-output-20261213/observations.md)。下一步针对后续新机制测量隔离投放和持久化，继续保留当前长窗的实际异常。

## L2.4 公开目录剩余有效期与 L7.3 迟到分页 VERIFIED

在分支准入策略下，快分支有效期 350 ms，慢分支另持有 420 ms。旧实现的单页及双页缓存命中仍下发 323、322 ms，冷读分别为 350、349 ms。新实现在分支记录单调时钟过期点，聚合时重算剩余有效期。两种构建中四个过期场景均为零，短等待对照仍为正。[旧观测](../results/l2-refresh-ttl-before-20261213/report.json) · [Release](../results/l2-l7-late-20261213/Release-ttl/report.json) · [ASan/UBSan](../results/l2-l7-late-20261213/Debug-ttl/report.json)

在独立夹具中延后连接关闭后的回收事件，在此间注入正常的迟到第一页。旧网关仍访问第二页，修复后 `branch_done` 先解绑已结束的传输，再拒绝已关闭目录的后续操作。两个构建均只访问第一页，回收后正常请求仍可获得两页。[原始交错](../results/l2-l7-late-20261213/old/report.json) · [修复后](../results/l2-l7-late-20261213/Release-page/report.json)。新增构建目标首次需重新生成 Makefile，显式配置后执行 `cmake --build <profile> --target mcpguard l7_page_gate approval_test_gate -j1`、`python3 -B tests/integration/l7_late_page.py <gateway> <gate.so>`、`python3 -B tests/integration/l2_catalog_freshness.py <gateway>`。两构建目录分支、刷新、换代、分页、重试和预算定向回归各 7/7。[回归日志](../results/l2-l7-late-20261213/Debug-related.log)

## L3.6 持久化失败回退和 L1/L9 异步投放记录 VERIFIED

在临时私有数据库上真实持有独占锁。结构档回退后，旧程序发送四个跨度、共 25 种属性，生成数和入库数也无法核平。修改 `src/trace/sink.c`、`include/trace_spool.h`、`src/net/stats.c` 和 `tools/spool_accounting.py`。继续沿用原有内存发送和留存策略，直接发送、关键跨度保留、按请求保留均按所选属性档编码。用 `mcpguard_telemetry_spool_fallback_spans_total` 单独记录转入内存路径的跨度，实际交付另计。两构建执行 `TMPDIR=/dev/shm python3 -B tests/integration/l3_fallback.py <gateway> --output <新目录>` 各通过 7 例。结构档发出的属性键为零，未配置持久化的对照仍有 25 种。关联回归各 7/7。[旧观测](../results/l3-fallback-20261213/old/report.json) · [Release](../results/l3-fallback-20261213/Release/report.json) · [ASan/UBSan](../results/l3-fallback-20261213/Debug/report.json)

L1 新增可选 `--checkpoint-offers N`，单独线程在锁外同步投放记录，按 ID 核对最终结果。首个 fsync 挂起时后续三项已到达上游。写入失败、缺行、重行、改值和截断均被拒绝。使用 tmpfs 验证并发与核算。[实测及命令](../results/l1-checkpoint-delivery-20261213/measurement.md)。四小时原进程后续独立 60 秒观测中，WSL 全局 I/O 压力 full 增量下降至约 0.17 秒，网关等待 p9_client_rpc 有 2/300 次，投放迟到 3 次。[观测](../results/l0-io-observation-20261213/subsequent.json)。原长窗从未换用新构建，不能把自然恢复归因于改动。

## L0.4 独立维护候选预检 VERIFIED，正式门禁 DEFERRED

为避免把调度和遥测实验策略混入 2.3，`tools/l0_maintenance.patch` 仅移植取消回调输出、公开目录剩余 TTL、迟到分页、持久化不可用时的字段保护和核算。原 r2、正在运行的长窗和后续队列输入保持原样。新候选包含 271 份输入，原有 85 个 CTest 加 9 个定向测试。[候选身份](../results/l0-maintenance-inputs-20261213/inputs.json)

执行 `python3 -B tools/l0_release_candidate.py <独立目录>` 后，Release 与 Debug 分别配置 CMake，Debug 使用 `-DMCPGUARD_SANITIZE=ON`。执行 `cmake --build <profile> --target mcpguard l7_page_gate -j1` 以及 `ctest --test-dir <profile> --output-on-failure -R '^(l0[.]semantic_(verifier|lifecycle)|l1[.]cancel_output|l2[.]catalog_freshness|l7[.]late_page|l3[.]spool_fallback)$'`。[Release 6/6](../results/l0-maintenance-inputs-20261213/Release-preflight.log) · [ASan/UBSan 6/6](../results/l0-maintenance-inputs-20261213/Debug-preflight.log)

`tools/l0_release_gate.py --maintenance --preflight-only` 核对源码、补丁、构建程序和两个二进制。回执的三个单元测试通过，覆盖错误路径、非零退出、回执差异和内容变更。[监督证据](../results/l0-maintenance-supervisor-20261213/observed.txt)。维护候选监督只在 r2 监督退出且长窗回执与独立验证相符后获得排他运行机会，不重做投放。r2 无法提供已验证的长窗输出时需要先解决其失败。两套发布门禁都没有交付 ZIP，验收时优先检查维护候选真实终态。

## L7.3 OTLP 初始化失败与领取顺序 VERIFIED

通过仅链接到测试目标的 C 包装器模拟 `curl_easy_init` 返回空值。旧网关没有发送任何 HTTP 请求，仍记录一次尝试并把一组待发记录置为 UNKNOWN。研究构建改为只在能发起传输时领取，初始化在生产锁外按现有 100–2,000 ms 的上限退避，独立记录初始化失败次数。两次短暂失败后正常确认一次；持续失败期间不领取，重启后只发送一次。发送线程创建失败时同步回退，遥测主线程创建失败时业务仍能完成，内存保留路径也能恢复。[旧反例](../results/l7-export-init-20261213/old/report.json) · [新结果](../results/l7-export-init-20261213/Release/report.json)

执行 `cmake --build <profile> --target mcpguard l7_export_init -j1`，`TMPDIR=/dev/shm python3 -B tests/integration/l7_export_init.py <profile>/l7_export_init --output <新目录>`。Release、Debug ASan/UBSan 和定向 ThreadSanitizer 各通过 7 项。TSan 使用独立 `-fsanitize=thread -fno-omit-frame-pointer -fno-pie` 构建，链接 `-fsanitize=thread -no-pie`，只对夹具进程使用 `setarch "$(uname -m)" -R`。真实主目标在 Release、Debug 中定向回归各 8/8，覆盖异步停机、回退、投放日志、迟到分页、目录有效期、HTTP 确认和生命周期。三个构建各 21 个证据文件通过摘要复核。[ASan/UBSan](../results/l7-export-init-20261213/Debug/manifest.json) · [TSan](../results/l7-export-init-20261213/TSAN/manifest.json) · [回归](../results/l7-export-init-20261213/Debug-related.log)。该变更属于研究构建，早先冻结的独立 2.3 候选仍需另行评估初始化失败的边界。

## L3.6 固定预算的关键组保留 REJECTED_HYPOTHESIS

首个普通请求组的响应被采集端暂停 300 ms，同一计划下连续三个工具请求得到预期上游 503。三行容量、相同内存额度下，180 ms 时异步生产队列已清空，同步仍有 12 个跨度。但异步数据库已有一个在途和两个关键待发组，最后一个关键组的四个跨度因行上限被拒。同步在首组确认后可回收该记录，三个关键组都交付。正反顺序两对均为异步 2/3、同步 3/3。四行控制下两对都为 3/3。没有重复或未知交付。避免将队列缩短等同于诊断证据保留改善，异步仍为可选模式。

使用 `TMPDIR=/dev/shm nice -n 19 python3 -B tests/integration/l3_row_pairs.py Release/mcpguard paired --expected-sha256 3721a139bc68533cc74a764342ec2c5535b2317095009b87a5e67311975eea57 --protocol pairs-protocol.md`，复核四对实际 Trace ID、请求顺序、清单摘要与行限额损失。该屏障窗口只证明边界反例。[预声明](../results/l3-row-pairs-design-20261213/protocol.md) · [四对结果](../results/l3-row-pairs-20261213/report.json)

## L6.3 负响应边界和 L3.6 / L9 在线对照

业务负响应实测 VERIFIED。合成上游两次操作均返回相同的 HTTP 200 和 isError=true。一条已写一次，另一条零写入。固定写所有者将两条都记为状态 4，重启前后重试第一条都只发生预检，返回 409。该状态表示明确的业务负响应，无法据此推断未产生副作用。[两构建证据和实测命令](../results/l7-business-error-20261213/witness.md)

`tests/integration/l1_capacity.py` 增加慢应答、每第四次拒收、中段拒收和健康采集端。按请求核对 audit 和采集端跨度身份，区分生成、入库、拒收、确认以及无法在日志中观测到的关键跨度。四种配置各有 10 次功能投放。另用 `python3 -B tools/l3_paired.py maintenance-control Release/mcpguard delivery-smoke --smoke` 做三臂配对，三个计划摘要相同，均 8 次业务成功、2 次主动取消，7/10 请求组全部确认。原 2.3 不提供槽位和上传字节计数，明确写为未测，使用独立采集端正文计费。两个判据测试通过。[功能样本](../results/l3-delivery-smoke-20261213/0/paired.json)

L9 独立容量对照 DEFERRED。固定 296 个输入，计划 12 个三臂窗口合计 13,824 次投放。监督脚本在维护门禁退出后核对前序及排他锁，实测目录位于 WSL 原生文件系统，结束后再将原始证据复制到项目目录做摘要检查。尚无正式结果。[预声明](l3-equal-budget.md) · [冻结身份](../results/l3-paired-supervisor-20261213/gateways.sha256) · [监督进程](../results/l3-paired-supervisor-20261213/observed.txt)

## L7.2 分页模型、L4.6 撤销和 L4.7 决策位置 VERIFIED

`python -B tools/l7_catalog_model.py` 在双路模型中加入每路至多一次续页。参考模型 666 个状态、1,257 条边，迟到续页负控制最短反例为右路准入、连接关闭、继续下一页。遗漏释放的四步反例仍可检出。此处计数属于模型空间。[状态和反例](../results/l7-page-model-20261213/model.json)

完整安全授权撤销与遥测拒收切片每臂 10 次调用和一次登记，O7 在 5 条成功投递中判对 4 条，另 5 条无诊断输出。观察到工具撤销被归到目标上游，实际由网关拒绝。初次导出因跨度缺少可选属性中断，修正投影后仅从原始回执离线恢复。[采集和评分](../results/l4-revocation-gaps-design-20261213/collection.md)。本切片已转为决策位置研究的开发数据。

`tools/l4_decision_sites.py` 保留 O7 的原始输出，另以唯一网关根、父子关联和失败拒绝记录区分决策位置与目标。执行 `python3 -B tests/integration/l4_decision_sites.py Release/mcpguard sites --protocol sites.md`。初始临时目录缺少接收器依赖，补充后首次实际采集完成。两条随机路由合计 20 个盲测请求，原始 O7 12/20，按决策位置核对为 20/20，非策略样本均正确。三个单元测试覆盖缺根、冲突、重名目标保留及真实上游故障。只适用于可信的单网关输入。[预声明](../results/l4-decision-sites-design-20261213/protocol.md) · [分项结果](../results/l4-decision-sites-20261213/report.json)

L0.1 四分之三检查点后观察到恢复，1,555,200 次计划投放对应累计确认 280,021 个跨度，1,563,840 次对应 284,433 个，累计拒收稳定于 7,426。此时待发仍为 127 组，未到终态。[进程和增长](../results/l0-io-observation-20261213/three-quarter.json)

## L10.3 分阶段复现包 VERIFIED，正式交付未开始

[阶段性 ZIP](../deliverables/MCPGuard-Long-Horizon-research-snapshot-20261213.zip) 为 4,972,881 字节，SHA-256 为 `e314a9dbef00d8df1fcfd9f234847803467d476822b6c4a6608f8c17a53b2334`。研究、双跳实验和独立 2.3 维护候选分别绑定原始清单、Linux 二进制与内层源码，总计 828 份输入。研究构建的 CMake 文件按清单复原，投放器使用配套试验副本。41 个 Ubuntu 包的本机版权声明逐项核对，SPDX 通过项目已保存的官方 2.3 Schema。[身份](../results/l10-research-inputs-20261213/identities.json) · [复现说明](l10-reproduction.md)

从项目根执行 `python -B -m tools.l10_snapshot <新ZIP>`。WSL 内存目录解压后执行 `sha256sum -c SHA256SUMS` 与 `python3 -B -m tools.l10_snapshot --verify <ZIP>`，核对 1,208 个文件及三套内层源码。非支配前沿、480 个调用的计数和决策点预测与存档内容一致，两张 SVG、两份 CSV 与图表清单逐字节一致。解压源码单独构建并执行复现说明中的六项测试，全部通过。[核验](../results/l10-replay-20261213/verified.json) · [独立回归](../results/l10-replay-20261213/replay.log)。此包没有包含仍在运行的原始长窗、模型权重或历史发布全集。

## 2.3 单次正式门禁排队更正

早先两个发布候选的待机脚本会导致两次完整门禁。停止前核对 boot ID、完整命令、父子关系和未创建的测量目录。仅结束本轮创建的三个未执行等待项，均退出 143；其中一个是需要改接新门禁的 L3 等待器。[更正记录](../results/l0-final-supervisor-20261213/superseded-waiters.json)。已有四小时、八小时、L1 和模型进程及数据均未更换。旧维护候选作为后续 L3 对照保留。前述两套门禁排队信息由本节取代。

单一候选补入 `tools/l0_export_init.patch`，保留 2.3 同步导出。首次装配因多包含 L8 测试被清单检查拒绝，修正选取边界。275 份输入、85 个原有测试及 10 个附加测试，两个构建各 4/4 预检通过。实际执行 `cmake --build <profile> --target mcpguard l7_export_init -j1` 及 `ctest --test-dir <profile> --output-on-failure -R '^(l0[.]semantic_(verifier|lifecycle)|l7[.]export_init|l3[.]spool_fallback)$'`。回执控制 3/3，包含目录越界和被替换文件反例。正式门禁尚未开始，等原监督链释放资源，随后是相同冻结输入的 L3 三臂对照。[候选](../results/l0-final-inputs-20261213/inputs.json) · [唯一发布监督](../results/l0-final-supervisor-20261213/observed.txt) · [L3 后续监督](../results/l3-final-supervisor-20261213/observed.txt)

[网络程序设计课程报告](long-horizon-network-report.md) 的 16 个本地引用已核对，所用实测覆盖取消、槽位、租约与遥测反压。此前阶段 ZIP 保留其原始身份及当时的排队快照，当前接续以工作区 NEXT_TASK.json 为准。

## L0.4 打包门槛与协议矩阵

`tools/package_v23_release.py` 仅在唯一监督进程成功退出、两套 CTest 项数与冻结清单一致、SDK 与安装步骤成功、源和二进制及 SBOM 身份匹配、两个长窗原始证据与回执一致时允许归档。执行 `python3 -B -m unittest discover -s tests/unit -p l0_packaging_test.py -v` 通过 3 项构造性和反例测试。实际执行正式打包入口，缺少监督成功回执，按预期拒绝，未产生正式 ZIP。准备工作已核对，完整发布仍 DEFERRED。[测试](../results/l0-final-archive-guard-20261213/tests.log) · [拒绝记录](../results/l0-final-archive-guard-20261213/not-ready.log) · [能力矩阵](protocol.md) · [已知限制](v2.3-release.md)

## L0.1 四小时 r2 VERIFIED，L0.3 八小时 RUNNING_EXPERIMENT

四小时 2,073,600 次计划投放全部有终态，四个退出码均为 0，1,441 个时序点通过核对。网关和采集端均确认 557,048 个跨度，末次已测 12 个资源与字节指标归零。按终态分类记录 528,110 次普通 HTTP 200、1,357,371 次 503、220 次 504、100,064 次首进度后主动取消、76,763 次调度迟到漏发、10,743 次客户端容量漏发和 329 次传输错误。网关取消计数为 100,274，不能假设它们全部与主动取消一一对应。

与冻结源码的校验器摘要核对后，执行 `python -B results/l0-4h-acceptance-20261213/s11_acceptance.py results/v23-s11-cancel-4h-20261213-r2`，输出与监督回执解析后完全相同。执行 `python -B -m tools.s11_semantic_acceptance results/v23-s11-cancel-4h-20261213-r2`。这批原始证据缺少逐次业务正文、SSE 最终载荷、取消对端对应、FD 恢复基线和上下文计数。验收范围为冻结的投放记录、聚合计数与排空。[独立校验](../results/l0-4h-acceptance-20261213/verified.json) · [范围](../results/l0-4h-acceptance-20261213/scope.json) · [时间线](../results/v23-s11-cancel-supervisor-20261213-r2/timeline.json)

原监督于北京时间 05:08:32 完成新速率短测并接续八小时。执行 `python3 -B tools/long_window_status.py --observe-seconds 15`，核对 34675 → 924268 → 924269 → 924274 进程链及相同冻结哈希，投放从 4,680 增到 6,240，计划 4,492,800 次。[接续证据](../results/l0-4h-acceptance-20261213/transition.json)。实时断点只列正在进行的八小时，正式门禁使用冻结的双窗口 plan.json。

## L9.5 监督进程检查竞态 VERIFIED

八小时窗口进入采集端恢复阶段后，状态程序列出线程再读取 children 时遇到已退出的 2222924 号临时线程。确认原网关、上级进程、程序摘要及投放仍正常。修改 `tools/long_window_status.py`，仅跳过读取时已消失的普通线程，最后必须读主线程。执行 `python3 -B -m unittest discover -s tests/unit -p l0_supervisor_test.py -k vanished -v`，普通线程退出、主线程消失和权限错误三条路径符合预期。随后 `python3 -B tools/long_window_status.py --observe-seconds 12` 观察到 3,453,840→3,455,400，状态 live_and_advancing。[回归](../results/l9-thread-exit-20261213/test.log) · [实测](../results/l9-thread-exit-20261213/live.json)。

## L0.3 八小时终态 VERIFIED，L0.4 单次门禁 IN_PROGRESS

冻结试验时钟为 WSL monotonic。原始记录报告 28,804.596 秒，4,492,800 个计划索引均有结果。8 小时是该时钟口径，Windows 的开始和监督退出时间戳相差约 7 小时 47 分，不能另称为独立墙钟证明。2,881 个时序点通过验证。普通 HTTP 200 为 1,105,624 次，503 为 3,209,225 次，504 为 65 次，主动取消 166,098 次，调度迟到 9,574 次，容量漏发 2,207 次，传输错误 7 次。网关记录取消 166,095 次，不能按请求一一归因。确认 1,052,819 个跨度，7,141 个批次拒收，末端队列和暂存归零。[时间线](../results/v23-s11-cancel-8h-supervisor-20261213/s11_timeline.json) · [独立结果](../results/l0-final-gate-20261213/frozen-28800.log)

L1 冻结等工作量主对照及敏感性窗口全部结束。Qwen2.5 的非管理员本地 CPU 任务完成，四份原始声明均不可评分，不能将约束后的四份匹配记作模型事实正确。正式监督已用冻结版 `tools/s11_acceptance.py` 独立复核 4h 和 8h 的 CSV 及清单，两个结果均与原监督一致。随后启动 2.3 的唯一正式门禁。[独立核验范围](../results/l0-final-gate-20261213/scope-frozen-28800.log) · [门禁执行记录](../results/l0-final-gate-20261213/steps.json)。

## L1 / L2 与 L8 正式结果，L0.4 经典目录回归待修复

离线复核 `python -B tools/l1_pair_analysis.py <新目录>` 的 180 个文件、11 份窗口子清单和 16,416 个计划索引。72/s 单慢槽的 6 对主窗口达到预设门槛。快工具中位增加 7.5625 次/秒，配对中位差的描述性区间 6.75–9.1875，总 Goodput 中位增加 7.875 次/秒。代价是成功 p95、p99 六对均升高，新增 690 次上游派发，目录完成率有两对下降超过 8 个百分点。双槽和全安全敏感性窗都没有快工具增益。[结果、代价与条件](../results/l1-paired-analysis-20261213/README.md)

`python -B results/l8-role-analysis-20261213/check.py` 关联 10 次真实网关与业务派发。模型尝试 12 次，错节点后两次探测均由客户端拒绝。原始 JSON 可评分率 0/4，原始事实正确率无分母。约束输出 4/4 匹配，工具流程完整 2/4。保留两项结论的区分。[逐事件复核](../results/l8-role-analysis-20261213/README.md)

正式 Release 首次回归 94/95。M2 经典私有合并目录要求保留 500 ms，有效期老化影响了其中的公开分支。已将修复限定到注册表路径，原断言与日志保持。L3 已获得独立测量锁，后续监督只在它退出后装配单处修正，复测经典合同与注册表过期两组，再接续未通过的构建门禁。已核对的长窗回执不重新投放。[失败记录](../results/l0-final-gate-20261213/Release-ctest.log) · [进程隔离](../results/l0-corrected-supervisor-20261213/observed.txt)。

## L3.6 / L9 三臂计量 VERIFIED，主判据无定论

36 个实验臂全部完成，13,824 个计划均实际投放。慢采集端下完整组确认比例的配对中位差为 +41.02 个百分点，总业务 Goodput 差为零，关键跨度的总分母因接纳前损失无法完整观测，按原方案综合判据为 null。执行 `python -B -m tools.l3_delivery_bounds results/l3-paired-delivery-20261213 results/l3-delivery-bounds-20261213` 校验 662 项摘要，独立计算缺失边界。慢应答的实际发送字节和 CPU 都上升，间歇拒收下关键跨度确认率两对均下降。[逐条件结果及限制](../results/l3-delivery-bounds-20261213/findings.md)

L3 监督在进入冻结目录后将退出文件相对写在该处，首次接续脚本找不到标记，未启动构建而退出 65。实际 L3 原退出码与实验退出码均为 0，已核对原路径和两份清单。[原始证明位置](../results/l0-corrected-supervisor-20261213-r2/l3-proof.sha256)。恢复脚本使用原始文件内容，不补写旧监督目录。

L0.4 仅修改 `src/net/proxy.c` 的注册表判断，旧源码和失败日志保留。两种构建的经典目录与注册表老化测试各 2/2。校验仅该文件有变更，沿用初次门禁四项已通过的长窗复核，公共代理代码变化后的正式二进制重新执行未通过的 Release 门禁并将执行 Debug、安装、Web、SDK、SBOM。[单行修改](../results/l0-corrected-inputs-20261213/change.diff) · [接续记录](../results/l0-corrected-gate-20261213/steps.json)。

## L0.4 正式门禁 VERIFIED

修正源码归档摘要 `eb09b1e43d782de828e9a7ddc92fdb69a5ff5aa442b09dd8e413b9fd653629eb`。Release 二进制 `197d9da8ece4df714a8ba1f6f851c8ff8f77af447355893cf80e6da7480c930d`，配置前缀的安装程序 `ddf33c5b62bb420c9b34a076fb1202a945f79788274589ba0cf7b867eec6fbdb`。在修正目录依次执行 `cmake --build <profile> -j2`、`ctest --test-dir <profile> --output-on-failure --no-tests=error -j1`。Release 95/95，Debug ASan/UBSan 95/95。安装后真实工作流、只读拒绝、Web 静态资源与同源检查、旧版 SDK 会话和现代 SDK 分页、订阅、MRTR 互操作通过。41 个 Ubuntu 依赖包，SPDX 2.3 Schema 校验退出 0，jsonschema 命令行程序提示未来弃用。正式监督退出 0。[18 项步骤](../results/l0-corrected-gate-20261213/steps.json) · [清单](../results/l0-corrected-gate-20261213/manifest.json)。

## L0 2.3 本机正式交付 VERIFIED

执行 `python3 -B -m tools.package_v23_release <独立目录>/MCPGuard-2.3-release.zip`。CRC、逐项 SHA-256 与复制后外部校验均通过。Windows 独立读取 827 个成员并复核原始四小时和八小时的各文件摘要、投放数、正式 Release、安装入口、两份 95/95 日志及源码清单。正式包为 63,341,570 字节，[ZIP](../deliverables/MCPGuard-2.3-release.zip) · [摘要](../deliverables/MCPGuard-2.3-release.zip.sha256) · [独立核对](../results/l0-delivery-20261213/independent.json)。后续版本使用独立门禁和新输出。

## L10.5–L10.6 研究结果和 2.4 本地候选

独立冻结 330 份输入。[新研究报告](l10-research-findings.md) 覆盖 RQ1–RQ7，19 个本地引用已核对。两项研究方向已有实测，尚未完成与外部最接近方法的等预算实现对照。2.4 研究构建与已发布 2.3 独立。

Release 首轮 114/115，`p5.upstream_bearer` 在已批准预检之后出现 TLS 证书核验失败。保留失败日志。相同程序独立诊断和 `ctest -R '^p5[.]upstream_bearer$'` 都通过。诊断采到 1,370 个墙钟与单调时钟对，最大时差变化约 23 微秒，无法据此确定首次原因。没有关闭证书检查。Debug ASan/UBSan 首轮 115/115，完整安装、Web、SDK、SPDX 通过。安装程序启用分支刷新、异步导出、关键单发、boundary 字段和投放检查点，10 次 HTTP 200 对应 8 次业务完成、2 次主动取消，拒收两批，获确认关键跨度 6/6。[实际步骤和退出码](../results/l10-research-gate-20261213/steps.tsv) · [首次诊断](../results/l10-research-gate-20261213/tls-diagnostic.json) · [安装实测](../results/l10-research-gate-20261213/installed-smoke/branch-refresh/summary.json)

执行 `python3 -B -m tools.l10_qualified_inputs`。受测源码、Release、Debug、安装入口、实验组件和前端归档共 435 个文件。逐项核对 CTest 名称集合、安装二进制和 SBOM 身份、归档摘要。[独立构建](../results/l10-qualified-20261213/checks.json)。未将研究候选标为稳定版，首轮 TLS 失败仍需保留。

## 2026-12-14 · R1–R10 实际接续

远端 main 与 archive-20261213 都解析为 ff6806e09f4baee13ba1fa3eda9d14f6c05f290f。原工程 L10.3 结果包 22,229,270 字节，经 Get-FileHash 核实与外部复现记录一致，摘要见 NEXT_TASK.json。保留旧 L3 判据 null。未复跑历史长窗。

R1 在原资格网关和独立本机测试进程中实测，Release、ASan/UBSan 各 190 次有效证书传输，均无新核验失败。两构建各四类证书负例都返回 502，curl 60 相同而验证子码不同。已执行 `python -B results/r1-tls-design-20261214/verify.py`。首次异常保留 UNKNOWN_ROOT_CAUSE。[窗口与命令](../results/r1-tls-design-20261214/README.md)

独立冻结任务同步推进。R3 以原始基准加调度改动测量，16,128 个计划全部实发。六个主窗的无效目录派发由 263 降为 0，慢调用减少 4，保留长尾反例。[判据、数据和方法](r3-results.md)。R5/R6 的新保留集用 96 个真实请求比较 13 个策略和 5 种预算，三个主比较 Holm 校正后均未达到门槛。[复核](r5-holdout.md)。R7 在同样持有跨网关链接时两种方法均判对 18/18，24 个缺失观测工作流均弃判。[边界](r7-findings.md)。R2 独立计量正在验证，R8 暂处于模型开发集。

## R2 数量闭合、R4 预算与 R8 本机模型

真实压力下 160 个生成关键跨度中，128 个进入队列，32 个在入队前丢失。9 个关键跨度的部分确认场景仅能确定 5 至 6 个获确认。SIGKILL 前首批已发送，重启恢复 4 个未知跨度并只重放未领取组。3 版库升级至 4 版后旧分类为未知。两构建通过 65 组暂存上限及过期测试，实际 SQL 页数用尽仍闭合。早期 Debug 启动超时单列。执行 `python3 -B tests/integration/r2_accounting.py <gateway> --output <新目录>` 及 `r4_wire.py`，同步与异步均严格执行 POST 正文上限。[计量规则、控制与结果](r2-accounting.md)。R4 预声明的受限实验采用同一独立 Release 0b139d25…，尚待终态。

同步完成 [R8 新本机任务](r8-findings.md)。保留集 8 份语法约束报告都能解析，只有 2 份完整正确，原工具会话与普通报告均无可评分结构。错误角色 8 次均在网关被拒。首次开发集网络错误保留，验证与保留用同一冻结协议。R7 同信息链接对照 18/18 与候选持平。R5 六窗比较 G 为 51/96，G+UniSage 55/96，G+OTel 49/96，E+ 42/96；Holm 校正后三项主假设未通过。

## R4 正式对照 VERIFIED，R9 新候选 RUNNING_EXPERIMENT

48 臂共 7,488 次实发，单臂正文总量 242,256–262,119 字节。慢端关键单发四组合批对固定四组合批的关键确认率中位提高 25 个百分点，仍低于异步单组。间歇拒收下完整组比例下降 4.17 个百分点。[测量和独立核算](r4-findings.md)。

新 2.4 候选经 12 秒和 60 秒预演、重算摘要的反例、完整安全和控制面等五项定向验证。阶梯短窗每秒 36、96、144 次，552 次实发，310 次语义完成，包含双主体、订阅、SSE、取消和间歇拒收。暂停后只读核查发现 WSL 发行版已停止，未出现 R9 正式进程或目录。恢复空闲 WSL 后核查输入和网关程序摘要，首次启动正式四小时窗口。实际进程链 351→353→358，启动标识和 nonce 见 NEXT_TASK.json。首次看到 60 项计划及实发。正在测量，不重启。

## R10 离线工具与 R9 在途检查

同一进程链的实发计数由 60 增至 1,800，尚无正式终态。长窗测量期间准备独立复核工具，不动冻结程序。Windows 执行 `python -B -m unittest discover -s tests/unit -p r10_accounting_test.py -v`，9 项通过，覆盖将 [5,6] 错改为精确数的反例和状态 1 的账本。13 份 R2、R4 快照另行核对。[持续无应答补充窗](r10-outage.md)的 5 项单元检查通过，实际测量待 R9 结束。新增网络写锁夹具、打包、Web、门禁与复核程序待实测。R3 逐表独立核算证实自适应策略减少 267 次上游派发，目录完成集合各得失 100 次。

## R9 用户取消后续长窗，R10 正式门禁进行中

用户取消长窗要求后，于 17:05 核实 nonce、启动时钟、映像与父子关系，通过 pidfd 向本次监督器发出 SIGTERM。监督器写入 interrupted，返回 1，原进程链已退出。四小时终态未取得，另行预声明的持续无应答实验未启动。两项均不续跑。

`python3 -B -m tools.r10_prefix <capture>` 按最后完整检查点重核 3,120 个请求，2,080 个正确结果、520 次策略拒绝、520 次同连接首帧后取消及 EOF，上游 5,200 次。含登记 21,847 个跨度全部在接收日志中匹配，检查点时已确认 21,840 个，不推断停机后排空。后续 33 条客户端记录保留但不计分。[原始收据](../results/r9-formal-20261214/exit.json)与[前缀核算](../results/r9-formal-20261214/prefix.json)分列。

`py -3.12 -B tools/r10_web.py results/r10-web-20261214` 构建与 9 项 Web 单测通过。`py -3.12 -B -m tools.r10_replay --raw <独立解压目录>` 已用本地原始包完成全量离线核算，未重投历史流量。门禁脚本见 results/r10-supervisor-20261214/run.sh。Release 重建摘要与短窗一致；R5 单元测试所需验证集文件在旧构建树内缺失，保留首轮，另建带归档数据的独立目录复测。

## 2.4 本机交付 · VERIFIED（按用户调整后的短窗范围）

`bash tools/r10_gate.sh` 的实际参数见[监督入口](../results/r10-supervisor-20261214/run.sh)。从冻结源码新构建，Release 摘要与受测候选相同。首轮 Release 121/122、Debug ASan/UBSan 120/122，原入口退出 1。未重跑全套。两者的 R5 缺失验证集，用 `bash tools/r10_fixture.sh results/r10-gate-20261214/fixture-recheck` 另行配置，分别按 `ctest -V -R '^r5\.sampling$'` 通过 16 项。Debug 重放检查出现计数尚不匹配，修改 tests/integration/l3_spool_stages.py 等待阶段指标发布，保留所有精确断言。在独立副本上关联原程序，`ctest -V -R '^l3\.spool_stages$'` 两套均核对 32 个唯一跨度和 3 个重放组。最终两套各 122 个用例均有通过证据。

`python3 -B -m tools.r10_check results/r10-gate-20261214 results/r10-web-20261214` 核对首轮与定向复测、两种导出模式的真实事务竞争、安装应用、Web、SDK 和两份各 41 个依赖包的 SPDX 清单。初次校验脚本未区分 Debian 包架构后缀和 SPDX 包名，已改为分别核对包名、版本、架构与版权摘要。两份 schema 校验通过。[复核收据](../results/r10-release-20261214/checks.json)与[发布说明](release-2.4.md)保留适用范围。

使用 `python3 -B -m tools.r10_archive` 的 raw、build、sums、source 和 bundle 子命令整理分层归档。当前无活动进程，不重启长窗。下一步仅作解压后的离线复核。旧版本、外部历史数据和远端标签保持原样。

独立解压检查发现首次打包将 Web 步骤和测试日志留在源码层，单独读取二进制层时缺步骤文件。保留最初试包，修订 tools/r10_archive.py 在二进制层同时收齐步骤和日志。最终解压校验使用 docs/r10-unpack.md 所列命令，外部回执位于组合 ZIP 同目录的 MCPGuard-2.4-verification.txt。

## 2026-12-14 课程设计收尾 · VERIFIED

以 cb63c3e 为起点，工作分支 course/console-demo-20261214。[操作与答辩](course-demo.md) · [证据与已知限制](../results/course-20261214/README.md)。最近代码提交 f9a21e6。本次交付独立于历史研究包。

- 5e81433 修正 L3 的完整同次轮询条件并固定历史源码版本，3 个定向单测、两份原二进制的真实重放与历史摘要反例通过。补充 Node/npm 前置检查并修正 R8 指定工具及顺序的表述。
- c84370d 在受控实验队列中增加显式开启的固定探测，沿用管理鉴权、指纹审批与控制线程。5 项 CTest、实际管理资源和独立失败、取消、超时回收检查通过。
- f9a21e6 在 React 控制台显示六阶段演示。WSL 执行 npm --prefix web-admin ci、test、run build 和 make demo-v2-check。最终前端 19/19。Chrome 两轮真实会话分别为 run-fwafvws3、run-2mmyklec，均核验 200 → 403 → 200 → 503 → 200、九项控制提交、角色权限及断线恢复。最后一次重建与浏览器返回三项静态资源摘要一致。首次环境和集成问题及修复见本次记录。

演示进程均已退出。再次使用请从普通用户 WSL 终端按指南运行 make demo-v2。历史长窗保持停止，未运行模型或新增长期实验。

## 2026-12-14 · ZCode CLI 个人套餐与被动实时调用 VERIFIED

基于 deac117 的 live/zcode-20261214 分支。ef58817 增加终态观察环、明确错误来源与指纹变化，74dbc4d 提供持续运行及 ZCode 原生工作区接入，5845e0e 增加实时调用首页和浏览器测试。旧课程演示单独保留。见[本机接入与 GUI 演示](zcode-live.md)、[C 及 Web 验收](../results/zcode-20261214/README.md)。

Windows ZCode CLI 0.18.4 通过智谱个人 Coding Plan 使用 GLM-5.4，现代 HTTP 2026-07-28 直接连接 127.0.0.1:18787/mcp。四轮实际工具执行数分别为 2、1、0、1。第二轮关闭网页，第三轮定义变化导致目录隐藏，第四轮管理端确认后发起新调用。模型在最后一轮对上一轮可用工具的回顾与真实目录矛盾，原文已保留。独立脚本、Sanitizer 和 25 项前端单测分列，未使用历史或其他模型记录替代客户端结果。

运行 python3 -B results/zcode-20261214/reconcile.py 可复核。当前临时进程已退出，第一版指纹和 ZCode 专用工作区已保留。后续 make live 后由用户在 ZCode GUI 打开 MCPGuard-Live 演示。按要求未操作 ZCode GUI，未启动长窗。

## 2026-12-15 · 青绿山水控制台与 ZCode 桌面联调 VERIFIED

在 23e4d32 上增量修改，界面代码 e2be763。指纹读取分开 202、200 和失败，两处实时审批均需与真实定义及指纹匹配。提供四类筛选、调用详情和上游跨度。前端 30 项单测、真实 C 静态服务、审批临时环境和两次原课程按钮流程通过。大屏列宽复核单独记录。学校原模板报告、独立离线 HTML 与提示词在本机打包，不写入生产构建。

Windows ZCode 4.2.0.11320 桌面端通过个人套餐 GLM-5.4 实测。初问未连接，经 /reload 发现 2 个工具，综合任务执行 2 次。监控页关闭后只探测端口，重开可见第 5 条记录。两次建连 403、432 微秒，HTTP 均为 200。[实测与失败记录](../results/landscape-20261215/README.md)。此前 zcode_live 字段仍指 12 月 14 日 CLI 历史验收，桌面结果以 landscape_20261215 为准。

运行 python3 -B results/landscape-20261215/verify.py 复核，不重新投放业务或重启长窗。

## 2026-12-15 · 课程报告定稿与城楼标志 VERIFIED

登录页、侧栏和离线演示使用双檐城楼。主画卷等比缩放，手机端重新取景。浏览器检查标志轮廓、日轮比例、列表和详情。保留桌面端实测，新增独立的四客户端回环实验。140 个 MCP ping 应答均匹配，监控缓冲区保留 128 条，覆盖 12 条。

学校模板报告只呈现当前实现。移除页底注释、脚注标号和对话过程，改按通信结构、访问控制、分段时延和并发结果组织。17 页、6 图、4 表，封面四项个人信息留空。随包和从源码编译的网关均通过隔离启动及双工具调用。见[本轮复核与本机交付位置](../results/course-report-20261215/README.md)。

运行 `python3 -B results/course-report-20261215/check.py results/course-report-20261215/trial-1` 可离线核对并发数据。

## 2026-12-16 · 现场启动恢复与 Windows 桌面入口 VERIFIED

默认实例的启动器已退出，网关仍占用 18787、18788，两个上游已停止。核实会话、可执行文件、父子关系、锁与在用连接后，通过 pidfd 向该残留实例发送 SIGTERM，确认端口释放。旧版在隔离环境中复现了父进程退出 10 秒后网关仍然监听的问题。具体触发启动器退出的操作未知。

`tools/live.py` 增加监听端口诊断，处理挂断，并在独立进程中设置 Linux 父进程退出信号后执行网关。启动器突然消失时，回归测试要求网关退出并能重新绑定四个端口。曾观察到退出状态 -SIGTERM，最终一次为 0。正常停止仍要求启动器返回 0。`tools/live_session.py` 在读取状态和请求停止前校验服务归属。

Windows [桌面入口](zcode-live.md)使用独立 Chrome 或 Edge 窗口，默认只读。实际点击审批不属于启动过程。已在本机执行桌面 BAT 的 check 模式，验证默认实例、Windows 端口转发、三个构建产物和无界面 Chrome 登录。真实 ZCode 目录查询返回两个工具，未代替用户调用业务工具。管理员登录和切换使用隔离端口验证。未替用户进行可见桌面演示。

定向验证命令如下。WSL 在工程根目录执行，输出目录使用新名称。

```bash
binary="$HOME/.cache/mcpguard/zcode-20261214-build/mcpguard"
PYTHONPATH="$PWD" python3 -B tests/integration/live_service.py "$binary" "deliverables/Live-Recovery-20261216/service-check"
python3 -B tests/integration/live_parent_exit.py "$binary"
python3 -B tests/integration/live_session.py "$binary"
```

三项通过。Windows 的 `node tests/browser/desktop-launcher.cjs` 通过独立状态目录启动、复用、两种角色登录、退出、切换、恢复及停止。桌面入口依赖本机工程路径、已登记状态、已编译程序及 Windows 的 WSL 转发。脚本自测及复现结果保存在本机 `deliverables/Live-Recovery-20261216/`。
