# ZCode CLI 与 MCPGuard 真实联调 · 2026-12-14

**Windows ZCode CLI 已在同一真实个人套餐会话内完成四轮任务。** 工作区初始干净，基于 deac117，交付分支 live/zcode-20261214。实现提交为 ef58817、74dbc4d、5845e0e。最终主测 Debug 网关的 SHA-256 为 `f8fa15661a431a5019bf3c3e2c2f0d5bdb200889d93ca4317dfedd2b2cc27dca`，身份见[第一轮运行](round-ab/run.json)。[启动与 GUI 演示步骤](../../docs/zcode-live.md)和[持续模式说明](../../docs/live-serve.md)可直接使用。

## 客户端与接入

- 本机 Windows ZCode 桌面版 4.2.0.11320 随附 CLI 0.18.4，使用 Node 26.1.0 执行 D:\ZCode\resources\glm\zcode.cjs。CLI 文件 SHA-256 为 `cef22d5b7c8fd5dcc068a6638fe1c588b07c65a1e84b75565d5b221569357c9b`。本人通过官方 bigmodel 登录授权，实际提供方为 `account:bigmodel-individual-coding-plan`，模型为 GLM-5.4。个人套餐和此前返回 429/1113 的 BigModel Coding Plan 2 API Key 通道分开。
- 实际工作区为 `C:\Users\24305\ZCodeProject\MCPGuard-Live`。工作区内的 .zcode/config.json 指向 WSL2 的 `http://127.0.0.1:18787/mcp`。用户配置没有同名服务。CLI 原生 mcp/list 初次返回 untrusted，通过声明来源与本地地址核对后，使用 workspace/mcp/trust 提交本次声明摘要，接入后为 connected，现代协议 2026-07-28。server/discover、tools/list 和 tools/call 在真实网关可见。此客户端无需 /mcp/legacy 或桥接。
- [客户端事件摘录](client-events.json)取自 ZCode CLI 当日运行日志，仅保留本次会话、轮次、工具名、版本、来源及时间等必要字段，不收录密钥和推理内容。CLI 回答为原输出的可交付字段，保留其原文。四轮选用 guarded，显式移除常用终端、文件、浏览器等工具，仅在专用工作区针对明确的只读诊断任务使用。可核查的工具执行仅有下表四次。个人套餐会话 ID 为 `sess_936b420a-610e-4803-9dee-a1fcddb6233b`。
- 本轮按要求仅通过 CLI 操作 ZCode，未操作桌面 GUI。Windows 浏览器实测对象为 MCPGuard 的管理网页，通过无头 Chrome 自动化操作。没有 ZCode GUI 截图或录屏。GUI 工作区复用、权限确认和最终答辩由用户在桌面端执行。不能用本轮 CLI 记录代替桌面实机验收。

## 真实结果

| 自然任务 | ZCode 与网关 | 核对结果 |
|---|---|---|
| [A · 运行指标与端口](task-a-individual/cli.json) | metrics__sample、diagnostics__probe 均 200 | 活跃 1，排队 0，上游请求 1，Reactor 定时器峰值 9,185 μs，TCP connected，154 μs |
| [B · 仅重新检查端口](task-b-individual/cli.json) | 已关闭监控浏览器，只有 diagnostics__probe 业务调用 | 新 Trace，TCP connected，200 μs。[重开及重连记录](reopen-b/result.json)保留了这条调用 |
| [C · 工具定义变更](hidden-individual/cli.json) | 新进程启动第二版，实际目录只剩 metrics__sample，零业务调用 | 网关目录 HTTP 200，diagnostics__probe 因 definition_quarantined 隐藏。模型回答本轮不可测。真实客户端没有产生 403 业务调用 |
| [D · 批准后重新提问](retry-individual/cli.json) | 目录恢复为 2 个工具，新的 diagnostics__probe 返回 200 | TCP connected，104 μs，与新上游时间戳一致。模型随后自称上轮工具也可用，此说法与 C 轮目录矛盾，已保留错误原文 |

### 关联与时钟

A、B 来自 run-zyoltfxi，[网关观测](round-ab/calls.json)、[实际 Trace](round-ab/gateway.json)、[上游执行](round-ab/upstream.json)。C、D 来自 run-q82sdu0z。CLI 的 traceId 是客户端轮次标识。网关分配独立 trace_id，不能把两种标识当成相同值。按单客户端会话、轮次、工具、顺序、返回值和 observed_at_ms 关联。在网关与 HTTPS 工具内部，按真实 trace_id 和父子跨度精确核对。A、B、D 共四条不同的业务 Trace。JSON-RPC ID 可跨会话复用。

[监控 A](monitor-a/result.json)在首个业务请求前打开，观察器使用 DOM 节点首次出现时的 Date.now()。两条调用的浏览器时间减网关 at_ms 分别为 513、497 ms。Windows 与 WSL 的墙钟有偏移，不能将其直接当作精确的纯延迟。同一 Windows 时钟上，ZCode 工具完成到 DOM 可见分别为 **282、269 ms**，工具开始到 DOM 可见分别为 306、279 ms。该区间不包括模型生成回答的时间。仅记录这两次观测，不作分位数或容量推断。

### 审批与重启

1. [停止网关时的 CLI 配置检测](stopped.json)仍指向同一个端口，协商失败、零工具，没有连接两个上游的其他声明。重启后清空旧代际。首次浏览器重启脚本把停机期预期的连接拒绝一并判错，[原记录](restart/result.json)保留。改为只在明确模拟断线或停机期间单列对应网络错误后，[再测](restart-2/result.json)检查了重新登录、新代际和空列表。
2. 第二版仅改变端口探测工具的描述与 node.maxLength。对照[启动快照](round-hidden/definitions.json)与[实际批准和待审摘要](round-hidden/pins.json)，从 48 变为 16。[只读管理角色提交审批](round-hidden/reader-post.json)返回 403。该 403 属于管理权限。
3. 审核差异后通过无头浏览器明确点击批准，[控制回执](admin/result.json)显示票号 1 已应用。[数据库审计](round-approved/audit.json)仅表示提交。批准前后 calls 记录逐项相同，证明没有自动重试。D 轮重新发现和调用后得到[新请求](round-retry/calls.json)及[真实上游结果](round-retry/upstream.json)。
4. 恢复第一版重新审核原指纹后，[ZCode 最终目录](restored.json)恢复 2 个工具。保留状态与本机配置，测试进程退出，18787–18790 均释放。下次直接 make live，不重复 enroll。

## 可核验材料

[空列表](monitor-a/waiting.png) · [实时主页](monitor-a/monitor.png) · [指标详情](monitor-a/metrics__sample.png) · [端口详情](monitor-a/diagnostics__probe.png) · [450 像素窄窗](monitor-a/narrow.png) · [只读目录变化](pending-reader/pending.png) · [审批前](admin/approve.png) · [审批后](admin/monitor.png) · [重启后新实例](restart-2/new-instance.png)

所有自然任务通过 `py -3.12 -X utf8 -B tools/zcode_live.py ask --guarded --prompt <对应任务原文>` 执行，B、C、D 用 --resume 接续 A 返回的 sessionId。网页命令为 `node tests/browser/live.cjs <新目录> <模式>`，模式包括 watch、read、pending、approve、restart。Chrome 由 CHROME 和已有 playwright-core 的 NODE_PATH 指定。watch 等待外部 ZCode 实际调用，read 验证重开及断网重连，approve 仅向 /approve 发一次 POST，restart 需要配合网关重启。所有页面测试均未调用 /experiments/run。

离线复核命令为 `python3 -B results/zcode-20261214/reconcile.py`。Windows 与 WSL 的 [核算结果](verification.json)一致，命令重定向产生的换行符不同。无需模型或网络。

| 其他测试 | 边界 |
|---|---|
| [C 网关与 Sanitizer](core/README.md) | Python 回环、真实 C/HTTP，覆盖目录、游标、覆盖丢失、跨代、敏感信息、401 来源、撤销及错误。原 Debug 8 项和 Sanitizer 4 项、各自新增 live.calls、最终来源反例和定向复测逐组记录。缺失测试库导致的首轮失败及单项复测均保留 |
| [服务脚本](service/trial2/verified.json) | 独立端口，验证凭据隔离、数据面认证、身份错误、旧版显式开关、目录变化、直接 403、重启复用和清理。首次 Python 通过但 WSL 包装器退出 1，第二次扩充用例后均为 0。并有[独立 make live 启动测试](service/make-live.json) |
| [前端测试及构建](web/README.md) | 25/25，含合成游标与过期响应。最终构建和在用三项静态资源逐字节一致。真实网页证据另列 |
| 首次受限尝试 | [非交互 build 的真实回答](A/cli.json)虽进程退出 0，工具因客户端缺少逐次授权而被拒。另一轮调试外层本想传 guarded 但未传入，仍为 build，未作为成功证据。早期 API Key 通道无可用资源包，试用本地模型也未完成工具执行，均未计入个人套餐验收。临时本地模型及测试网关已停止，不再依赖千问 |
