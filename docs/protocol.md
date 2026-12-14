# MCPGuard 协议矩阵

## ZCode 实时模式

Windows ZCode CLI 0.18.4 实测以 HTTP 连接 WSL2 的 `POST /mcp`，显式使用 `2026-07-28`，执行 server/discover、tools/list 和 tools/call。ZCode 自然任务走现代入口。未将兼容入口或 SDK 验证计入本次客户端结果。[实测边界](../results/zcode-20261214/README.md)

管理面可选 `GET /calls`。启用 `MCPGUARD_LIVE_CALLS=on` 并配置 Trace 接收器后，两种管理角色可按代际读取。首次无参数返回最近 16 条，指定 `?epoch=<control_epoch>&after=0` 从最早保留处开始，用 next 续读。每进程保留 128 个终态，响应上限 64 KiB。序号被覆盖用 lost 表示，采集摘要丢失用 dropped 表示，跨进程用 reset 提示。仅记录实际完成或中断的请求。管理读取和指标查询不制造新业务。HTTP 200 仍可能有业务错误或目录过滤。[接口及反例](../results/zcode-20261214/core/README.md)

## 2.4 已测增量

| 范围 | 观测与限制 |
|---|---|
| 目录分支准入 | `MCPGUARD_QUEUE_POLICY=adaptive-branch` 使用已观测的占槽时间、剩余期限和空闲槽位。保留授权、指纹预检、主体与租户限制。默认 FIFO。[功能与负载边界](r3-results.md) |
| OTLP 生成计量 | 在入队前识别关键跨度。排空后核对分阶段计数。部分确认只报告可证区间，旧库未分类跨度保留未知。版本 4 遥测库采用单写入者。[计量与迁移](r2-accounting.md) |
| OTLP 发送限额 | `MCPGUARD_OTLP_SPOOL_WIRE_BYTES` 对该进程的 POST 正文计费。失败尝试仍扣费，0 禁止发送，未配置时不附加上限。跨进程限额需由外部控制剩余值。[字节和重放证据](r4-findings.md) |
| 双主体及流式 | [新候选高负载短窗](../results/r9-preflight-20261214/pressure/report.json)实际发出 552 项，310 项语义完成，82 次首帧后取消，47 次排队超时，113 次主体上限拒绝。[控制面、订阅和 MRTR](../results/r9-preflight-20261214/outcomes.txt)分别验收 |
| 离线诊断 | [同输入外部对照](r5-external-baselines.md)、[跨网关归属](r7-findings.md)和[模型输出评分](r8-findings.md)都在网关外完成。研究选择器未改动默认 MCP 行为，也未增加对外协议版本 |

## 长期研发中的增量能力

| 范围 | 实测行为 |
|---|---|
| 管理发布收据 | 管理端用 `control_epoch` 和票号核对本次进程中完成的操作。管理页按 `control_pending` 判断是否有已提交操作等待应用。审计记录中的 `outcome_scope=sqlite_commit` 说明数据库已提交，控制进程重启后重新读取数据面配置和授权代际。[重启证据](../results/l6-receipt-pending-20261213/Release/manifest.json) |
| 目录分支调度 | 研究配置 `MCPGUARD_QUEUE_POLICY=branch` 在有界队列中独立预约目录分支。未开始的分支继续受原截止时间和先到者顺序限制，完整安全模式沿用逐分支审批。[同工作量检查](../results/l2-same-work-20261213/report.json) |
| 出站 HTTP/2 | 同一 TLS 连接的双主体并发、一个流取消、另一个流独立完成和后续连接复用已验证。两个构建均观察到对端复位延后约 351 ms，无法保证对端在 150 ms 内停止。[实测与参考](../results/l8-h2-transport-build-20261213/observations.md) |
| 持久化遥测 | `MCPGUARD_OTLP_SPOOL_PROFILE=boundary` 选择阶段字段，`MCPGUARD_OTLP_SPOOL_WIRE_POLICY=critical-single` 使关键组独立发送。原有结构档位、单组发送仍为默认。[候选实测](../results/l3-critical-single-20261213/report.json) |
| 并发刷新 | 研究策略 `MCPGUARD_QUEUE_POLICY=branch-refresh` 限制同代际、已配置缓存、非旧协议且安全模式关闭的刷新并发。复用要求上游明确 public 且尚在有效期内。私有结果仍独立获取，完整安全预检照常执行。[场景](../results/l2-refresh-Release-20261213-r3/report.json) |
| 可选字段和发送模式 | 研究档 `diagnostic-upload` 为失败上游保留上传字节。`MCPGUARD_OTLP_SPOOL_EXPORT=async` 将单批发送移交独立线程，SQLite 仍由组装线程独占。三行限额下可能比同步少确认一个关键组，所以默认同步。[容量反例](../results/l3-row-pairs-20261213/report.json) |

## 2.3 当前支持范围

| 领域 | 状态 | 实际范围 |
|---|---|---|
| 现代 MCP `2026-07-28` | 有限支持 | `/mcp` POST，`server/discover`、`ping`、`tools/list`、`tools/call`，JSON 及请求级 SSE。 |
| 下游工具目录分页 | 有限支持 | `MCPGUARD_DOWNSTREAM_PAGE_SIZE` 为已认证主体开启本机不透明游标。5 秒有效，每主体 2 个、全局 16 个快照，每快照最多 64 KiB 序列化内容。重复续页稳定。配置发布、撤销及重启使旧游标失效。已实际验证 HTTP 行为。 [分页规约](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination) |
| 会话式旧版 `2025-11-25` | 有限支持 | `/mcp/legacy` 受限初始化、会话、请求取消和事件恢复。作用域主体模式仅接受现代端点。 |
| MRTR 与参数镜像 | 分别有限支持 | 现代启用并受工具约束。MRTR 票据仅在签发实例有效。参数镜像与同一工具的 MRTR 明确拒绝组合，写账本另有限制。 |
| 工具目录通知 | 有限支持 | 本地 `subscriptions/listen` 接受 `toolsListChanged`。普通事件可合并，紧急撤销立即终结已有流。资源订阅、提示目录变化、上游通知转发、跨实例订阅迁移和通知重放未开放。 [官方 SDK 订阅语义](https://py.sdk.modelcontextprotocol.io/v2/api/mcp/client/subscriptions/) |
| 出站传输 | 有限支持 | 固定上游 HTTP/HTTPS，可信地址范围限制的 DNS，HTTPS 上游证书校验。真实 ALPN `h2` 用例覆盖目录和 `READ_ONLY` 工具。显式写及未知副作用业务调用使用独立 HTTP/1.1 连接。 [HTTP/2 实测](../results/v23-s9-http2-20261212/manifest.json) |
| 额外传输与认证 | 当前未验证 | stdio 适配、入站 HTTP/2 或原生 TLS、mTLS 与 OAuth 资源服务器验收未完成。HTTP/2 大规模多路复用和跨主机部署待测。 |
| 多实例与外部部署 | 本机有限验收 | 固定写所有者、匹配快照的短期写授权及管理发布确认已实测。Docker Compose 和独立第二台 Linux 主机保持外部阻塞。 |
| 2.3 本机发布构建 | 门禁通过 | 注册表中公开目录聚合扣除其余分支等待时间，经典模式沿用原 TTL 约定。已关闭的目录不会追取迟到续页。取消计数实时更新，逐次 stderr 输出改为退出时尽力汇总。SQLite 暂存不可用时，内存回退保留原字段档。发送句柄尚未取得时不领取持久化记录。[正式验收](../results/l0-corrected-gate-20261213/manifest.json) |
| 交付状态 | 有限可观测 | `mcpguard_telemetry_spool_fallback_spans_total` 表示转到内存路径的数量。`mcpguard_telemetry_export_init_failures_total` 独立统计发送准备失败。两项都不能当作采集端确认。显式写的负应答不能证明没有副作用。[写入反例](../results/l7-business-error-20261213/witness.md) |

## 历史协议验收与实现演进

## 现代端点 /mcp

| 接口 | 当前范围 |
|---|---|
| `2026-07-28` POST `/mcp` | JSON 请求，JSON 和请求范围内的工具调用 SSE 应答 |
| `server/discover`、`ping` | 网关本地应答 |
| `tools/list` | 静态注册上游的单页目录。单上游保留原缓存元数据，双上游取最短期限和最保守的共享范围 |
| `tools/call` | 按注册工具映射路由，校验上游响应 ID |
| 标准头与每请求元数据 | 校验 `MCP-Protocol-Version`、`Mcp-Method`、适用的 `Mcp-Name` 及 `params._meta` |
| 版本不支持 / 头部不一致 | HTTP 400，分别为 `-32022` / `-32020` |
| 客户端通知 | 当前无受支持的客户端通知类型，拒绝并返回空 HTTP 400 |
| GET、DELETE | HTTP 405 |
| MRTR、订阅、旧版会话与恢复 | 现代入口支持下述显式启用的状态型工具续接。订阅暂未支持。旧式有界会话和恢复见下方 U2 兼容矩阵 |
| 扩展头部 `Mcp-Param-*` | 当前工具没有声明 `x-mcp-header`，通用处理待实现 |

SSE 解析处理跨回调分片、多行 `data:`、CRLF/LF/CR、注释及空行。仅在收到匹配 ID 的最终应答并确认上游 HTTP 结束后完整结束下游流。已经开始的下游流出错时使用不完整 HTTP 流表示传输失败。现代模式忽略旧式会话和恢复头。

当前针对所列子集完成本地验证。正式规范见 [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)、[版本兼容](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning) 和 [基础协议](https://modelcontextprotocol.io/specification/2026-07-28/basic)。

## M3 安全扩展

| 功能 | 当前范围 |
|---|---|
| pattern | Bearer 令牌，目录、调用参数及应答规则，按工具限流 |
| full | 每次调用前重新发现并核对 SHA-256 基线，目录排除隔离工具，拒绝直接调用 |
| 应答结构 | full 检查 schema 子集、文本块和结构化结果，在标准 _meta 写入来源和不可信状态 |
| 拒绝 | 令牌错误 HTTP 401，调用限流 HTTP 429，策略拒绝 HTTP 403。已开始的 SSE 以同 ID 的 JSON-RPC 错误结束 |

## M4 实验性应答

故障打开时，注册工具调用可以返回合规 JSON-RPC 错误、HTTP 错误或工具失败结果，也可按显式规则发出坏 JSON、修改内容、切断 SSE、重复或交换同一 SSE 流内的通知。这些异常协议行为用于本机回归用例。HTTP 头已经写出时，HTTP 故障状态以该流上的 JSON-RPC 错误表示。关闭故障后按原 MCP 路径处理。

## M5 追踪载体

HTTP traceparent 存在时优先使用该载体。重复、无效、全零 ID 或保留版本触发新 trace。HTTP 载体缺失时使用合法的 params._meta.traceparent；可识别未来版本的公共前缀，转发统一版本 00。上游 HTTP 与 MCP _meta 的 traceparent 始终一致。响应 HTTP traceparent 提供网关端关联 ID。tracestate 与 baggage 暂不跨信任边界传播，网关不会将其写入日志或导出。

## M6 客户端恢复范围

确定性样例共享现有现代 MCP 客户端入口。只重试预定义的两个只读工具，重试使用新 JSON-RPC ID。失败的文档查询不降级。算术降级仅用于两次短暂传输故障，返回明确的 degraded 任务状态。网关保持独立的业务调用处理。

## M6 实验覆盖

综合实验通过现有现代 MCP 入口验证 tools/list、tools/call、分片 JSON 请求、JSON 与 SSE 响应，并用实际回包判断策略和恢复结果。性能客户端使用每请求独立连接。旧版初始化、会话与 SSE 恢复属于 M7 兼容范围，当前网关仍使用已验收的现代 MCP 路径。

## 2.0 U1 过载行为

网关准入拒绝和等待超时返回 HTTP 503，应用 Deadline 在应答提交前到期时返回 HTTP 504，已提交 SSE 时终止流。Mcpguard-Reason 是本机网关诊断响应头。现代 MCP 的方法、错误体与 SSE 完整响应依旧按原协议路径处理。独立旧版适配属于 U2。

## U2 兼容矩阵

| 客户端 | 现代上游 2026-07-28 | 显式配置的旧版上游 2025-11-25 |
|---|---|---|
| 现代 /mcp | 现有单页工具目录、工具调用和请求范围内的 SSE | 单页目录及工具调用，C 网关发起独立旧版上游初始化，有会话的上游按单次操作传递其会话 ID |
| 旧版 /mcp/legacy | 有界旧版会话、单页目录、JSON/SSE 工具调用 | 同样的下游旧会话与现代内部校验；上游旧会话独立，限定单次操作 |

兼容入口支持 initialize、notifications/initialized、tools/list、tools/call、ping、作用域内取消与 DELETE。GET 只恢复已保留的本会话最近完成的 POST SSE；无游标时为 405，回放记录已失效时为 410，不会跨流或跨会话发送。旧版发起新 GET 通知流、上游 GET 自动恢复、跨调用上游会话状态、任务增强与现代 MRTR/订阅不在当前范围。无意义或未协商的请求被拒绝。范围与限制见 [U2 ADR](v2-interop-adr.md)。

## U3 注册目录范围

schema_version 2 的目录由配置声明的上游条目聚合，每个上游最多匹配八个已注册原始工具名，公开名为 server_id__tool。目录可缺少某项已注册工具，其他工具的结构与审批独立处理。重复或未注册的工具会使整个上游目录分支被拒绝。失联分支不阻断其他有效目录分支。公共目录的有界缓存只用于显式开启的 security off 现代上游。旧版启动方式与 U2 的协议支持范围一致。

## 2.1 增量范围

- 上游现代工具目录以 `MCPGUARD_CATALOG_PAGES` 显式启用分页，默认 1，上限 8。整体上限沿用每上游八个注册工具，游标上限 256 字节。网关向下游合并为一页。任一中间页失败、工具名冲突或游标循环使该分支不参加聚合及缓存。完整模式预检核对全部页后才进入已有的审批流程。[官方分页规约](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination)
- `MCPGUARD_MRTR_TOOL` 只允许一个全模式已注册现代工具使用 JSON `requestState` 续接。最多 16 个未使用的句柄，有效期默认 30 秒，由 `MCPGUARD_MRTR_TTL_MS` 调整。句柄随校验通过的续接消费，绑定已认证凭据、同一配置代际、工具及参数，并要求独立 JSON-RPC ID。重启、路由发布或撤销会令已发句柄失效。
- `MCPGUARD_MRTR_FORMS=on` 对已宣告表单能力的客户端额外支持 `elicitation/create` 表单。表单使用已有的闭合原始类型 Schema 子集，上游询问和客户端回答分别经已有的输出和输入策略检查。每轮最多四项输入，允许混合表单与已批准的 URL，答案键和能力逐项对应。缺失、额外或不匹配的回答不会消费句柄。
- `MCPGUARD_MRTR_URL` 为选定工具批准一个固定 HTTPS 目的地。上游 URL 必须与配置完全匹配，客户端必须宣告 URL elicitation 能力。网关不导航。续接只允许 `accept`、`decline` 或 `cancel`，不接收内容。表单和 URL 型的上游响应可以省略 `requestState`，网关仍为客户端分配单次句柄，向上游发送回答时保留原来是否含状态的语义。当前 SDK 实验通过真实 HTTP 验证了状态续接、表单回调和 URL 回调。采样、roots、SSE 状态响应和旧版入口不在支持范围内。[MRTR 规约](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr) · [Elicitation 规约](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation)
- `MCPGUARD_PARAM_HEADER_TOOL` 为一个完整安全模式下注册的现代工具启用 `x-mcp-header`，默认关闭。声明必须位于仅经 `properties` 可达的 string、integer 或 boolean 参数，计入审批指纹。每个定义最多八个镜像头，后缀最多 32 个 ASCII 字符且忽略大小写保持唯一，值最多 256 字节。整数限于 JavaScript 安全范围，入站使用规范十进制。可接收规范 Base64 值，出站由审批定义与请求体重建。已识别入口中，缺失、重复、未知或不匹配的镜像头返回 HTTP 400 / `-32020`，业务调用不会派发。仅适用于现代入口到现代上游。同一工具不能同时启用 MRTR。以官方 Python SDK 2.0.0 完成真实 HTTP 验证。[Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
- schema_version 2 的注册上游可以使用 `https: true`，需要启动时显式加载 `MCPGUARD_UPSTREAM_CA`。可配置固定 `address` 并以 `tls_name` 钉住验证用的 DNS 名称。地址、名称、端口和传输方案由可信启动配置给出。默认连接仍为 127.0.0.1。远端固定名称不进行在线 DNS 解析。禁止跳转，保留证书链与主机名验证。已验收 IPv4/IPv6 回环及私有 veth 上的 IPv4/IPv6 非回环。

## 2.2 增量范围

- 完整安全模式的现代注册表可以用 `MCPGUARD_MRTR_CONFIG` 指定最多八个工具。根字段为 `tools` 和可选的全局 `pending`，每工具支持 `tool`、`forms`、`url`、`ttl_ms`、`operation_ms`、`rounds`、`pending`、`per_client`。全局最多 16 个在途预留或待输入票据。每位调用者的额度按工具计量。每工具 URL 仍固定为一个可信 HTTPS 地址。规则文件与原单工具环境变量需择一配置。镜像头与 MRTR 的同工具组合继续关闭。
- `MCPGUARD_CLIENT_TOKEN_SHA256` 可配置最多八个额外现代数据面凭据的 SHA-256，小写十六进制，逗号分隔。完整安全模式和可信注册表是启用条件。原主凭据继续有效，附加凭据只进入现代 MCP 路径。摘要与主凭据、管理或只读管理凭据重复会拒绝启动。
- 完整模式新支持 Draft 2020-12 的标量 `enum`、`const`、`minItems`、`maxItems`、`allOf` 和四个数值上下界关键字。数值比较限 json-c 有限浮点和 JavaScript 安全整数范围，`integer` 继续要求 JSON 整数表示。`anyOf`、`oneOf`、复杂枚举值和远程引用尚未开放。输入、输出定义均先检查支持子集和资源限额。[MCP Schema 方言](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) · [JSON Schema 验证词汇](https://json-schema.org/draft/2020-12/json-schema-validation)
- 现代 schema_version 2 注册上游可在 `tools` 数组旁指定 `tool_budget`。默认八项，绝对上限 64，仍遵守全请求体及全目录分页上限。向下游仍聚合为有界单页。
- 现代 HTTPS 注册表的 `auth_env` 只能引用独立的 `MCPGUARD_UPSTREAM_TOKEN_*`，且需完整安全模式。值从进程启动环境读取，轮换通过可信重启。引用标识绑定审批和启动路由。
- 现代 HTTPS 可用可信配置的 `tls_name` 和 `dns_cidr` 结合 `MCPGUARD_UPSTREAM_DNS_SERVER` 指定带端口的回环解析器。单个目标绑定从显式 CIDR 选择 A 或 AAAA。答复全部通过范围和地址类别检查才接受，最多 16 个。缓存不超过 DNS TTL 或 60 秒；过期或失败时拒绝该分支。每次新建连接并钉住已校验地址和 TLS 名称。DNSSEC、DNS-over-TCP 和自动双栈回退尚未开放。[libevent DNS](https://libevent.org/libevent-book/Ref9_dns.html)
- `MCPGUARD_SUBSCRIPTIONS=on` 在完整安全模式的现代注册表启用 `subscriptions/listen` 的本地 `toolsListChanged`。全局八条，每凭据两条，生命周期默认 30 秒，可设为 1–120 秒。订阅与普通工具预算隔离。仅发布本机控制面目录变更及撤销信号。资源和提示订阅、上游通知转发及重放尚未开放。[官方 Python SDK 订阅](https://py.sdk.modelcontextprotocol.io/v2/api/mcp/client/subscriptions/)

### 运行中的配置支持

| 功能 | 当前范围 |
|---|---|
| 固定绑定和 schema_version 1 | 启动时选择端口和协议 |
| schema_version 2 动态快照 | 本地信号发布并发预算与目录缓存时限，支持回滚到上一已提交版本 |
| 请求版本 | 已认证的 MCP 请求在响应头可见其绑定的配置版本。官方 SDK 互操作范围沿用上面的 U2 矩阵 |
| schema_version 2 内容规则 | 内嵌策略可随路由快照提交和回滚，响应头和 Trace 记录独立策略版本 |
| schema_version 2 工具映射 | 启用 catalog_version 后支持固定服务器内工具成员和顺序变更 |
| schema_version 2 实验故障规则 | 故障功能已启用时，内嵌规则可随新版本发布和回滚。外部故障文件由启动配置选择。详见 [故障快照 ADR](v2-fault-snapshot-adr.md) |
| 运行中更换上游身份、端口或协议 | 由启动配置指定 |

完整模式下，业务预检的指纹判定在 SQLite 工作线程完成。数据库或队列不可用时，预检返回 HTTP 403 与 baseline_unavailable，目录隐藏相应工具。RPC 入口及版本范围沿用 U2 兼容矩阵。

### 2.3 本机验证范围

| 接口或运行选项 | 行为 |
|---|---|
| schema 2 `authorization` | 能与路由一起提交和发布。已认证请求可见 `Mcpguard-Authorization-Generation`。撤销凭据或权限收窄后应答按请求状态拒绝或断开。 |
| 工具对象 `effect` | 可信配置支持 `READ_ONLY`、`IDEMPOTENT_WRITE`、`NON_IDEMPOTENT_WRITE` 和 `UNKNOWN_EFFECT`。显式写要求全安全模式。 |
| `_meta["io.mcpguard/operationId"]` | 启用 `MCPGUARD_OPERATION_LEDGER=on` 后，显式写需提供稳定的逻辑 ID。同一主体和工具下已记录或范围冲突的操作返回 409。网关丢失应答后保留未知结果。 |
| 管理 `/state` | 既有带认证回环管理端暴露已应用配置摘要、授权代际、撤销集合摘要和当前实例身份。发布提交的 202 表示接收，应用状态通过票据查询。 |
| 管理 `POST /write-lease` | 在固定 `MCPGUARD_WRITE_OWNER` 模式下接收 `instance_id`、`config_sha256`、`revocation_generation` 三个字符串。匹配后返回 204，授权为本地一秒；摘要冲突返回 409，写入失败关闭。实例环境和管理权限属于可信部署条件。 |
| 状态归属 | MRTR 票据归签发实例，续接到另一实例会拒绝。本机账本为单实例主写，实例身份由 `MCPGUARD_INSTANCE_ID` 指定。 |
| `MCPGUARD_OTLP_SPOOL_PROFILE=diagnostic` | 可选持久化遥测档位，包含诊断字段白名单，每条跨度仍受 1 KiB 上限。默认 `structure` 保留原持久化格式。 |

本机测试和未覆盖场景见 [2.3 进度](v2.3-progress.md) 与 [不变量](v2.3-invariants.md)。
