# ZCode Live 交接基线复核

2026 年 12 月 15 日按[提交 23e4d32](https://github.com/luzhitao9947/MCPGuard/commit/23e4d32b9d5e08747b4f2bc4afe905cfd0798805)核对 12 月 14 日归档。四轮来自同一个 Windows ZCode CLI 0.18.4 会话，模型为个人 Coding Plan 下的 GLM-5.4。此处执行离线证据复核，没有新增模型请求。新版网页与桌面端的验证另行记录。

## 结论

| 轮次 | 可见工具 | 上游实际执行 | 可从观测中得到的结论 |
|---|---:|---:|---|
| A | 2 | 2 | 活跃 1、排队 0、上游 1、定时器滞后峰值 9,185 μs。TCP 建连 154 μs |
| B | 2 | 1 | 关闭监控页后发起新的端口探测，建连 200 μs。重新登录后找到新 Trace |
| C | 1 | 0 | 目录查询 HTTP 200，同时记录 DENY 和 definition_quarantined。目录只列出 metrics__sample。另有只读管理角色访问 /approve 得到 403 |
| D | 2 | 1 | 管理员批准后重新提出任务，建连 104 μs。模型在回答末尾追述上轮工具可用，与 C 轮真实目录矛盾 |

[独立核对程序](check.py)从上游全部 mcp.tool.execute 反向核对业务请求集合，并检查响应读数、目录变化和审批前后快照。C 轮的隐藏、管理员批准、D 轮重试属于同一网关进程的三个累计快照，不能把它们当作三组独立流量累加。审批前后 gateway、upstream 和 calls 三份记录均相同。管理员票号 1 的运行时确认与 SQLite 提交审计分别检查。指纹绑定的两份定义同时改变描述和参数上限，node.maxLength 从 48 变为 16，gateway 共 7 个字符，两版均可容纳。

- [A、B 轮网关记录](../../zcode-20261214/round-ab/calls.json)与[上游记录](../../zcode-20261214/round-ab/upstream.json)共有 3 个工具执行事件。
- [C 轮目录](../../zcode-20261214/round-hidden/calls.json)、[工具定义](../../zcode-20261214/round-hidden/definitions.json)、[只读拒绝](../../zcode-20261214/round-hidden/reader-post.json)与[管理回执](../../zcode-20261214/admin/result.json)分别对应目录检查和管理操作。
- D 轮[网关根跨度](../../zcode-20261214/round-retry/gateway.json)与[上游接收和执行跨度](../../zcode-20261214/round-retry/upstream.json)按同一 trace_id 和父子 ID 关联。CLI 端[工具事件](../../zcode-20261214/client-events.json)通过会话、轮次、工具顺序及观测字段相互核对，客户端 traceId 和网关 trace_id 属于两套标识。

## 计时

| 业务请求 | /calls 终态 μs | 根跨度 μs | 目录预检 μs¹ | 业务转发 μs¹ | 工具执行跨度 μs | TCP 建连 μs |
|---|---:|---:|---:|---:|---:|---:|
| A 指标采样 | 8,567 | 8,578 | 4,437 | 3,289 | 747 | 不适用 |
| A 端口探测 | 5,020 | 5,030 | 2,213 | 2,092 | 163 | 154 |
| B 端口探测 | 5,972 | 5,982 | 2,627 | 2,698 | 207 | 200 |
| D 端口探测 | 6,303 | 6,381 | 3,287 | 1,991 | 111 | 104 |

¹ 预检与业务转发采用 /calls 中的 upstreams。独立 Trace 的两个分支值也保存在[复核数据](audit.json)中。[网关代码](../../../src/net/proxy.c#L467)先调用 live_finish，再结束根跨度。[上游代码](../../../src/net/upstream.c#L189)也有两次单独计时。D 轮的 1,991 μs 涵盖工具服务接收和处理的 218 μs，后者又涵盖 111 μs 的执行跨度及其内的 104 μs 建连时间。这些数字不能直接相加。6,303 与 6,381 的差值也不能当作某个独立模块的成本。

[浏览器首次观察](../../zcode-20261214/monitor-a/result.json)按 A 轮记录核对。Windows CLI 工具调用完成到同机 Chrome DOM 出现分别为 282、269 ms。浏览器时间减 WSL 的 at_ms 分别为 513、497 ms，混有跨系统时钟偏差。两种口径均未覆盖模型生成最终回答的时间。这两条记录不用于估计整体延迟分布。

## 重现

在项目根目录用 Python 3.12 运行。已在 Windows 执行以下三条命令，退出码均为 0。Git 模式依赖原始提交对象，另外两条在解压出的完整源码包也能使用。

~~~sh
python -B results/landscape-20261215/baseline/check.py --commit
python -B results/landscape-20261215/baseline/check.py
python -B results/landscape-20261215/baseline/test_check.py -v
~~~

1. [Git 模式](audit.json)固定历史提交读取原始 SHA256SUMS，核验 66 份核心与测试输入、7 份前端源码与锁文件。历史前端 dist 另存于构建工作区，本次未从 Git 取出那三份产物。新界面不要求匹配旧资产摘要。
2. [当前目录模式](export-check.json)使用随包清单核验数据，得到相同的四条执行链和计时值。此模式不主张复建旧程序。
3. [反例](test_check.py)在进程内改变单项记录并同步修改内存中的摘要，再进行语义复核。丢失终态、错误父子关系、重复工具执行、拒绝原因被替换、定义摘要错配五种情况均被识别。[单测输出](negative.log)
