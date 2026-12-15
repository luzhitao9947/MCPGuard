# MCPGuard

**青绿山水控制台与桌面实测**　[本轮结果与截图](results/landscape-20261215/README.md) · [ZCode 演示](docs/zcode-live.md) · [网络函数速查](docs/course-network.md)

实时调用页支持全部、工具调用、工具目录、关键事件四种筛选。指纹仍在读取、暂时不可用、已就绪三种状态分开显示。两处实时审批入口都要先核对当前定义与摘要，缺失时可重新获取证据。桌面端如在网关启动前打开，请先确认网关监听，再在 ZCode 输入 `/reload`。

**实时调用**　[ZCode 与个人 GLM 接入](docs/zcode-live.md) · [持续服务](docs/live-serve.md) · [实际 CLI 验收和网页截图](results/zcode-20261214/README.md)

在已登记工具的本机 WSL2 源码目录执行 `export PATH="$HOME/node22/bin:$PATH"`、`export BUILD_DIR="$HOME/.cache/mcpguard/zcode-20261214-build"` 和 `make live`。首次安装、只读登录、ZCode 专用工作区及审批过程见上方说明。ZCode 连接数据端 18787，浏览器连接管理端 18788。实时服务等待客户端请求，不运行课程脚本。原有六阶段教学入口仍用 `make demo-v2`。

**课程展示**　[启动与答辩脚本](docs/course-demo.md) · [网络与线程速查](docs/course-network.md) · [本轮验证记录](results/course-20261214/README.md)

**2.4 本地交付** · [快速复核](START_HERE.md) · [发布说明与已知问题](docs/release-2.4.md) · [协议矩阵](docs/protocol.md) · [研究结果](docs/l10-research-findings.md) · [数据索引](docs/r10-data-index.md)

本次增加可选的自适应目录分支准入、关键跨度生成计量和 OTLP 正文限额。默认仍使用 FIFO 与同步导出。数据库升级前请阅读[版本 4 遥测库迁移说明](docs/r2-accounting.md)。本次发布按用户要求使用短窗验收，未取得新版本四小时耐久结论。

WSL2 上运行的 C11 MCP 网关。当前版本适用于本机实验，带确定性 Agent、只读文档检索和算术样例，支持单上游与双上游的现代 MCP JSON/SSE 链路。

## Ubuntu 24.04 部署

在 WSL2 的 Ubuntu shell 中执行：

```bash
# 在当前源码仓库根目录执行
bash deploy/install-deps.sh
bash deploy/check-env.sh
export BUILD_DIR="$HOME/.cache/mcpguard/build"
make test
make demo
make asan
```

`make demo` 启动单上游样例，自动分配端口，展示实际发现、目录和调用应答，并回收进程。若要持续运行，可在三个终端分别启动：

```bash
python3 servers/documents.py --port 8788
python3 servers/operations.py --port 8789
make run PORT=8787 UPSTREAM_PORT=8788 OPERATIONS_PORT=8789
```

网关端点为 `http://127.0.0.1:8787/mcp`。只使用文档上游时省略 `OPERATIONS_PORT` 与第二个服务。各终端从项目目录启动。构建命令使用 `BUILD_DIR` 指定的目录。由于当前测试覆盖依赖 WSL Linux 的 epoll 关闭通知，建议在该环境运行。

### 安装到独立前缀

在构建时指定网关运行环境的可信安装前缀。管理实验使用该前缀内的固定脚本、依赖和用于计算实验源码摘要的 C 文件。

```bash
cmake -S . -B "$BUILD_DIR" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$HOME/.local/mcpguard"
cmake --build "$BUILD_DIR" --target mcpguard_install
cmake --install "$BUILD_DIR"
```

安装的入口为 `$HOME/.local/mcpguard/bin/mcpguard`。仅部署数据面及基础管理时可使用 `cmake --install "$BUILD_DIR" --component Runtime`。启用管理实验另需安装 `Experiments` 组件。发行打包可用 `DESTDIR` 暂存文件，运行前部署到配置时指定的前缀。管理实验继续要求非 root 账号及独立私有结果目录。

## 课程答辩与网页演示

从[六分钟答辩脚本](docs/course-demo.md)开始。[前端环境](docs/course-environment.md)和[网络、线程与 Agent 接入](docs/course-network.md)可用于准备提问。[本轮验证](results/course-20261214/README.md)记录两次浏览器操作，独立于历史 2.4 发布。

在 WSL2 的 Ubuntu 24.04 仓库根目录使用普通用户。首次执行 `bash deploy/install-deps.sh`，另行准备 Linux Node.js 22.21.1 与 npm 10.9.4。本机 Node 位于 `$HOME/node22/bin`。

~~~bash
export PATH="$HOME/node22/bin:$PATH"
export BUILD_DIR="$HOME/.cache/mcpguard/course-build"
make web-check
npm --prefix web-admin ci
npm --prefix web-admin test
npm --prefix web-admin run build
make demo-v2
~~~

再次演示时设置上述环境变量并运行 `make demo-v2` 即可。启动器重新构建页面，输出新的 Console 地址和两种管理凭据。投影时隐藏终端。用 Administrator 连接后进入「场景演示」，按页面次序操作。使用 Reader 可以回看证据。结束时按 Ctrl+C，等服务退出再开始下一轮。只做独立预检用 `make demo-v2-check`。

## 文档

- [架构与资源所有权](docs/architecture.md)
- [协议支持矩阵](docs/protocol.md)
- [信任边界](docs/threat-model.md)
- [实验口径](docs/experiments.md)
- [课程报告](docs/report.md)
- [技术决策](docs/decisions.md)
- [验收进度](docs/progress.md)
- [2.0 验收与续作](docs/v2-acceptance.md)
- [2.0 课程报告及演示](docs/v2-delivery.md)
- [2.1 开发进度](docs/v2.1-progress.md)
- [2.1 研究证据](docs/v2.1-report.md)
- [2.1 交付与续作](docs/v2.1-delivery.md)
- [2.2 开发断点](docs/v2.2-progress.md)
- [2.2 交付与续作](docs/v2.2-delivery.md)
- [2.2 持久化遥测与合批](docs/v2.2-telemetry.md)

## M3 安全测试与运行

运行 make security-test 可复核本地安全用例。启动完整模式前在 WSL 中配置：

~~~bash
export MCPGUARD_SECURITY=full
export MCPGUARD_POLICY="$PWD/configs/security.json"
export MCPGUARD_BASELINES="$HOME/.cache/mcpguard/baselines.sqlite"
export MCPGUARD_TOKEN="$(openssl rand -hex 32)"
make run PORT=8787 UPSTREAM_PORT=8788 OPERATIONS_PORT=8789
~~~

客户端为每个请求设置 Authorization Bearer 令牌。pattern 模式使用规则与访问控制，full 加入持久指纹及结构检查。首次通过策略的定义自动建基线。对待审变化，管理员检查实际定义后执行：

~~~bash
"$BUILD_DIR/mcpguard" --approve "$MCPGUARD_BASELINES" documents__search 8788 "$REVIEWED_SHA256"
~~~

待审 SHA-256 可从审计中的 fingerprint 字段取得。规则字段与信任边界见 [威胁模型](docs/threat-model.md)。

## M4 本机故障测试

make fault-test 自动启动回环上游和 C 网关并运行回归。要手动运行样例，在启动网关前设置：

~~~bash
export MCPGUARD_FAULTS=on
export MCPGUARD_FAULT_CONFIG="$PWD/configs/faults.json"
make run PORT=8787 UPSTREAM_PORT=8788
~~~

样例对请求 ID 为 demo-fault 的 documents__search 应答注入一次 150 毫秒延迟。关闭时设置 MCPGUARD_FAULTS=off。规则支持 tool、upstream、requestId、sequence、contains、startMs、endMs、probabilityBps 和 limit。direction 取 request、response 或 event；前两个读取请求或最终应答，event 用于 SSE 通知。value 对 delay 和 timeout 表示毫秒，对 http 表示 500、502 或 503。

## M5 分布式追踪

在 WSL 中运行 make trace-test 可验证双载体传播、采样、错误关联和采集端变慢时的队列边界。接入本机 OpenTelemetry Collector 时，另开终端使用 otelcol --config configs/otelcol.yaml 启动接收端，并在网关终端设置：

~~~bash
export MCPGUARD_TRACE_LOG="$HOME/.cache/mcpguard/trace.jsonl"
export MCPGUARD_OTLP_PORT=4318
make run
~~~

网关应答的 traceparent 可用于定位本地 JSONL 或 Collector 中的记录。只设 MCPGUARD_TRACE_LOG 可独立记录本地 JSONL。运行 python3 tools/trace_report.py "$MCPGUARD_TRACE_LOG" 可生成按 trace ID 和网关 span 关联的故障摘要。真实 Collector 自动联调用例支持以下命令：

~~~bash
PYTHONDONTWRITEBYTECODE=1 python3 tests/integration/m5.py "$BUILD_DIR/mcpguard" --collector /path/to/otelcol
~~~

## M6 确定性任务恢复

make recovery-test 验证两步本地任务。单独运行 python3 -m agents.recovery 8787 --recover 会先查询文档，再用算术工具计算文档数加二，并以 JSON 输出尝试及任务状态。安全模式下客户端从 MCPGUARD_TOKEN 读取令牌。固定只读步骤因传输失败或 HTTP 500、502、503、504 最多重试一次，算术步骤在两次短暂故障后可以本地计算并报告 degraded。授权或协议拒绝、业务结果错误、文档查询失败均保留失败结果。

## M6 一键综合实验

在项目目录执行以下命令。所有服务和实验客户端使用 WSL 回环地址，运行不需要付费 API 或 Docker。

~~~bash
make experiments BUILD_DIR="$HOME/.cache/mcpguard/build"
~~~

默认在 results 下创建带时间戳的独立运行目录。可通过 RESULTS_DIR 指定一个尚未创建的路径。每次运行生成 security.csv、faults.csv、performance.csv、manifest.json 和 summary.json。日常回归由 make test 中的 m6.experiments 执行缩小版。数据含义和验收边界见 [实验方法](docs/experiments.md)。

## 2.0 U1 准入与观测

默认 32 个活动请求，等待队列关闭。可通过启动环境测试其他资源配置：

| 环境变量 | 默认 | 范围与作用 |
|---|---:|---|
| MCPGUARD_MAX_ACTIVE | 32 | 全局活动请求 1–64 |
| MCPGUARD_DOCUMENTS_ACTIVE / MCPGUARD_OPERATIONS_ACTIVE | 等于全局 | 预约每个固定上游的槽位 1–64 |
| MCPGUARD_MAX_QUEUE | 0 | 等待队列 0–128，0 为关闭 |
| MCPGUARD_QUEUE_MS | 250 | 排队等待上限 1–5000 ms |
| MCPGUARD_DEADLINE_MS | 0 | 应用请求期限 0–10000 ms，0 为关闭 |
| MCPGUARD_METRICS | 关闭 | 设为 on 启用本机 GET /metrics |

队列采用 FIFO。响应头 Mcpguard-Reason 提供明确的准入、上游、故障或超时原因。开启 metrics 时，有限指标记录活动数、队列、缓冲、背压和原因；启用数据端令牌时抓取接口需要同一认证。

在 WSL 项目目录可执行串行对照：

~~~bash
make benchmark-v2 BUILD_DIR="$HOME/.cache/mcpguard/u1-final" \
  U0_BINARY="$HOME/.cache/mcpguard/u0-baseline-20261124T022100Z/build/mcpguard"
~~~

U0_BINARY 指向尚未加入 U1 的基线二进制。命令生成新的 V2_RESULTS_DIR，保存逐请求记录与汇总。历史阶段记录见 [升级进度](docs/v2-progress.md)。

## 2.0 U2 版本适配

默认提供原有现代端点 /mcp。设 MCPGUARD_LEGACY=on 后，在同一回环监听器增加 /mcp/legacy，用于 2025-11-25 的初始化、会话和工具调用。MCPGUARD_LEGACY_TTL_SECONDS 默认 300 秒，可设置为 1–3600。GET 只处理已缓存 SSE 的重放，使用会话 ID 与 Last-Event-ID。

MCPGUARD_DOCUMENTS_PROTOCOL 和 MCPGUARD_OPERATIONS_PROTOCOL 分别选择出站版本，默认 2026-07-28。只在确认对应上游实际运行旧协议时显式设为 2025-11-25。会话按单次上游操作建立，无跨调用的旧版上游业务状态。

~~~bash
make interoperability-test BUILD_DIR="$HOME/.cache/mcpguard/u2-final"
~~~

默认 HTTP 专项无需 SDK。安装独立的官方 Python SDK 1.26.0 测试环境后，还可以运行真实 SDK 客户端与服务器：

~~~bash
PYTHONDONTWRITEBYTECODE=1 python tests/integration/u2_sdk_probe.py \
  --gateway "$HOME/.cache/mcpguard/u2-final/mcpguard"
~~~

兼容边界与版本组合见 [协议矩阵](docs/protocol.md) 和 [U2 ADR](docs/v2-interop-adr.md)。

## 2.0 U3 启动配置快照

可用 configs/routes.example.json 声明现有两个绑定的端口和协议版本。采用文件模式时不再传入上游位置参数，也不同时设出站协议环境变量。启动命令如下。

~~~bash
export BUILD_DIR="$HOME/.cache/mcpguard/u3-startup"
make build
MCPGUARD_ROUTE_CONFIG="$PWD/configs/routes.example.json" "$BUILD_DIR/mcpguard" 8787
~~~

入口仍监听回环。运行中修改文件不影响已启动进程，重启时重新校验。原 make run 命令仍使用原有位置参数。详见 [配置 ADR](docs/v2-startup-config-adr.md)。

## 2.0 U3 多上游注册与审批

configs/registry.example.json 演示 schema_version 2。仍使用 MCPGUARD_ROUTE_CONFIG 启动。最多 8 个回环上游，每个上游可声明最多 8 个工具，Agent 使用 server_id__tool。单工具字段 tool 仍可用，多工具用 tools 数组，两者不可同时出现。可设置 max_active 单独限制注册服务。样例的 network-logs 可以用另一份 documents.py 回环样例服务验证。

full 模式的注册项首次发现需要审批。审计日志显示当前待审 fingerprint，核对实际定义、服务器、端口和协议后再批准。

~~~bash
"$BUILD_DIR/mcpguard" --approve-route "$MCPGUARD_BASELINES" documents__search "$REVIEWED_SHA256"
make registry-test BUILD_DIR="$HOME/.cache/mcpguard/u3-registry"
~~~

旧的 --approve 命令供经典绑定使用。完整模式的业务指纹检查通过后台 SQLite 线程处理。数据库忙或队列满时，相应业务调用返回 HTTP 403 与 baseline_unavailable，目录隐藏未经确认的工具。参见 [注册 ADR](docs/v2-registry-adr.md) 和 [业务审批 ADR](docs/v2-approval-worker-adr.md)。

## 2.0 U3 动态路由快照

schema_version 2 可选用本地信号提交新的并发预算和目录缓存时限。为每个网关实例准备一份独立且位于 WSL 本地文件系统的 SQLite 状态库。候选配置沿用启动配置的服务器、端口、协议和工具顺序，更新 config_version 后用原子重命名替换候选文件。使用不同的版本标识，避免混淆请求和追踪记录。

~~~bash
export MCPGUARD_ROUTE_CONFIG="$PWD/configs/registry.example.json"
export MCPGUARD_ROUTE_RELOAD="$HOME/.cache/mcpguard/registry-next.json"
export MCPGUARD_ROUTE_STATE="$HOME/.cache/mcpguard/route-snapshot.sqlite"
export MCPGUARD_METRICS=on
"$BUILD_DIR/mcpguard" 8787 & gateway_pid=$!
~~~

等网关打印监听地址，并完成候选文件替换后，执行 kill -HUP "$gateway_pid" 发布。需要回滚时执行 kill -USR1 "$gateway_pid"。

已认证的 MCP 响应头 Mcpguard-Config-Version 可用于核对请求绑定的版本。开启指标后，在现有权限校验下查询 /metrics 的 mcpguard_route_snapshot_total，查看 published、rejected 和 skipped。网关重启后从状态库恢复已提交版本。操作边界与故障语义见 [动态快照 ADR](docs/v2-snapshot-adr.md)。

启用 pattern 或 full 的动态配置可在 schema_version 2 中加入 policy_version 和 policy。此时省略 MCPGUARD_POLICY。policy 使用原规则对象格式，例如 {"rules":[]}。候选保留 callsPerSecond 和上游身份，规则变更使用新的策略版本。通过现有发布与回滚信号生效，并在已认证 MCP 响应的 Mcpguard-Policy-Version 中可见。 [策略快照 ADR](docs/v2-policy-snapshot-adr.md)

动态注册可配置独立的本地管理端口和令牌，并可用持久化撤销终止受影响的调用。配置变量、管理路径、反馈机制和重启语义见 [本地控制 ADR](docs/v2-control-adr.md)。
