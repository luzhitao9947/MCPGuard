# 网关只读观察接口 · 2026-12-14

本目录记录 **Python 回环客户端** 与真实 C 网关的测试。ZCode 的安装状态、模型选择和自然任务单独验收。基础提交为 `deac117`。首轮文件身份见 [sources.sha256](sources.sha256)，补充来源判定后的 C 源码、构建入口和新增测试以 [final-sources.sha256](final-sources.sha256) 为准。

## 最终来源判定与复测

[修复前反例](before-source.log)由实际 HTTP 通信复现。一个合法上游错误响应也可以返回 401，甚至在 data.reason 里给出 invalid_token。初版观察器只凭 HTTP 状态把它标成了网关认证失败。另一个已向上游派发的工具请求在途中被本地撤销，旧记录仍显示此前的 ALLOW。

修复仅补充来源与决定标记。入口实际鉴权失败才产生 auth_error。写入租约、MRTR、操作账本及在途撤销等本地拒绝路径在创建拒绝响应时标注本地决定。上游不受信任的错误内容不提供网关策略决定。HTTP 状态、协议报文、实际授权策略和是否派发均沿用原逻辑。

| 最终实测 | 上游状态 | 终态和安全决定 |
|---|---|---|
| 本地身份检查失败，HTTP 401 | 无上游 | auth_error、DENY、invalid_token |
| 客户端通过后上游返回 HTTP 401 | 预检 200，调用 401 | http_error，网关安全检查 ALLOW，不采信上游错误中的 reason |
| 已派发后本地撤销，HTTP 403 | 预检 200，调用 cancelled | denied、DENY、tool_revoked |

[实际命令](source.sh)先增量构建并运行新版 live_calls.py，两个构建均通过。对照 [Debug](source-debug.json) 和 [ASan/UBSan](source-asan.json) 的 terminals 第 6–8 项。[五项追加回归](source.out)首次 4/5，s6.operation_fence 依赖的 libapproval_test_gate.so 未随 mcpguard 单目标构建，追加构建 approval_test_gate 后用同一摘要的 Debug 程序[单项复测通过](source-fixture.out)。初次退出 8 保留，单项退出 0。MRTR、撤销、审批、上游凭据原有回归通过。没有重复运行其他阶段。

## 使用和数据边界

需要管理端、`MCPGUARD_LIVE_CALLS=on` 和已启用的 Trace 记录器。普通模式不注册 /calls。管理员与只读管理令牌都可读，数据面令牌不可访问。管理请求和数据端 /metrics 不计入环。对现代或已启用兼容入口的 POST，只在请求终结时写入一条摘要。没有连接阶段动画、用户身份推定或客户端种类推定。

- `GET /calls` 首次读取最近 16 条，按 seq 递增。用返回的 epoch 和 next 拼成 `GET /calls?epoch=<epoch>&after=<next>`。more 为真时可继续读取后续页。要从最早保留处读起，可使用同代际的 after=0。
- 保留 128 个终态，每条紧凑 JSON 至多 3,900 字节，每页总量小于 64 KiB。游标过旧时 lost 返回缺失条数。新进程重新产生控制代际，旧游标收到 reset=true 和新进程的最近一页。同代未来游标、重复参数或畸形请求返回 400。dropped 是该进程观察摘要分配失败或超过大小上限时的累计数量，独立于窗口覆盖和遥测工作队列。
- at_ms 是记录终态时的实时时钟。duration_us 使用单调时钟。request_id 展示受限 ASCII 字符串或整数的十进制文本，id_type 标明类型。超长、自由文本、与当前 Bearer 值相同的标识不展示。鉴权失败发生在请求体解析前，记录 HTTP 401 和 invalid_token，保持方法、工具及请求号为空。
- 只公布已注册的工具名和已知方法。每条记录最多给出 4 个上游跨度，其余计入 upstreams_omitted。Trace 与跨度使用网关真实标识。目录仅摘要前 8 个可见名称和总数。目录 HTTP 200 仍可能有单项 DENY，decision_tool 指向首个被拒工具。业务摘要仅选取 metrics__sample 的四个数值指标和 diagnostics__probe 的 TCP 状态、连接耗时。断开和缺证不标作成功。数据库及文件操作均留在原有路径，读取环不扫描日志。
- 对有已批及待批摘要的工具，/pins 在控制线程从已保存的分段指纹计算 changed_sections。启用 `MCPGUARD_PIN_HISTORY=on` 才能为新库保留这些分段。缺失所需指纹时值为 null。具体工具定义展示还需要绑定同一摘要的实际快照，不能用另一个版本替代。

## 来源判定补充前的验证

1. [首次反例](prior-errors.log)中兼容请求带不支持的 task 参数，服务端返回 HTTP 200 和 JSON-RPC -32602，初版观察器只看到 HTTP 成功。将旧版处理器实际返回的错误码传给终态后，[扩展验证](expanded.json)的 invalid_calls 中对应行为为 rpc_error，另一个现代请求因头部不符记录 HTTP 400、RPC -32020，未向上游转发。
2. [Debug 构建和定向命令](debug.sh)执行成功，[日志](debug.out)记录 8/8 CTest。覆盖原协议兼容、授权、指纹、Web、流式及生命周期。随后扩充 [live_calls.py](../../../tests/integration/live_calls.py) 以核对工具 isError、上游 503、策略拒绝、请求号保护和客户端中断。`python3 -B tests/integration/live_calls.py "$BUILD_DIR/mcpguard"` 的最终输出为 [expanded.json](expanded.json)。这是本机明文回环的独立夹具。
3. [ASan/UBSan 命令](sanitizer.sh)启用 leak 检查和遇错退出，扩展测试[原始结果](asan.json)与 [4 项相关 CTest](sanitizer.out) 均通过。首次构建的 make 有约 0.5 秒文件时钟偏移警告，保留在 sanitizer.err。[增量复核](recheck.sh)中两套程序摘要均保持不变，两套 `ctest -R '^live\.calls$'` 也分别通过，[日志](recheck.out)与退出码均已保存。
4. 断开消费后，4 个客户线程共发 140 次 ping。前游标 12，最新 152，保留 25 至 152，返回缺口 12。分页完整取得 128 个不同请求标识。重新启动后旧游标触发 reset，保留为空。目录审批场景在实际定义改变后得到 HTTP 403 和 inputSchema 变化，角色隔离、待审摘要、控制票号和应用状态均核对后发起新的真实调用。前后两次成功与中间拒绝即使使用同一 RPC ID 仍分别对应不同 Trace。
