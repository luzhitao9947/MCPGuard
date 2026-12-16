# 持续运行与本机授权工具

本机演示优先使用 [Windows 桌面启动器](zcode-live.md)。若出现 `Unable to bind loopback listener`，先确认报错中的端口和用途。18787、18788 属于 C 网关，18789、18790 属于启动器内的诊断服务。仅管理页可打开不足以证明整套服务就绪。

在 WSL 工程根目录运行 `python3 -B -m tools.live_session status` 可查看状态。处于 ready 时复用实例，starting 时等待。conflict 表示无法确认服务归属或端口冲突，应先核对占用方。stop 仅向已验证的本项目启动器发送退出信号，拒绝按端口杀进程。启动器收到终端挂断会清理子进程。Linux/WSL2 在启动器突然退出时也会向受管网关发送 SIGTERM。异常中断后若残留 current.json，启动判断仍以实际文件锁、进程和监听状态为准。

在 WSL2 Ubuntu 24.04 的普通用户终端进入仓库根目录。首次部署先用 [安装脚本](../deploy/install-deps.sh) 准备 C 依赖和 OpenSSL 命令，再按[前端环境](course-environment.md)准备 Linux 版 Node 和 npm。以下命令中的 Node 路径适用于本机。

~~~bash
bash deploy/install-deps.sh
export PATH="$HOME/node22/bin:$PATH"
export BUILD_DIR="$HOME/.cache/mcpguard/live-build"
make web-check
npm --prefix web-admin ci
make live LIVE_ARGS='--enroll'
~~~

**仅全新的状态目录使用一次 `--enroll`。** 这表示明确允许登记下表中两份本机固定的第一版定义。启动器发一次带 `live-initial-enrollment` 标识的 `tools/list`，通过 C 网关的 `--approve-route` 核对和批准首次待审摘要。已有指纹库或指定第二版时拒绝执行首次登记。若首次省略此选项，工具会在发现或预检时进入正常人工审批流程。无需删除旧库。

**后续启动**在同一终端使用 `make live`，新终端先设置 PATH 和 BUILD_DIR。保持前台运行，用启动输出中的实际地址。Ctrl+C 可结束本轮，正常退出后端口释放，令牌和授权库保留。监控页面可以独立打开或关闭。启动器不运行诊断工作流，不注入故障，也不启用网页实验队列。页面和浏览器不承担工具调度。默认只启用现代 HTTP 入口，`make live LIVE_ARGS='--legacy'` 才额外启用兼容路径 `/mcp/legacy`，这一选项仅对当前启动有效。

| 入口 | 默认地址 | 身份及用途 |
|---|---|---|
| 数据面 | `http://127.0.0.1:18787/mcp` | 客户端使用 data.token，仅向网关发请求 |
| 管理端 | `http://127.0.0.1:18788/` | admin.token 用于管理及审批，reader.token 只能查看 |
| 本机工具 | WSL 回环端口 18789 和 18790 | 网关验证本次启动的 HTTPS 证书及回环地址，每个上游另有独立临时凭据。不要把上游地址配置给客户端 |

使用 `--port` 和 `--admin-port` 可改变对外提供的两项本机地址。若数据地址或数据令牌有变化，必须更新客户端并重新加载会话。上游端口是工具指纹绑定的一部分，已运行过的目录应沿用原端口。端口已占用或状态目录已有其他进程持锁时启动会失败，核对终端错误和运行中的服务后再操作。

## 两个可调用的工具

| 工具 | 唯一参数 | 观察范围 |
|---|---|---|
| metrics__sample | `{"node":"gateway"}` | 用真实 HTTP 请求读取当前网关的活动数、排队数、上游请求数、Reactor 计时器滞后峰值及采样时间 |
| diagnostics__probe | `{"node":"gateway"}` | 向本机已登记的网关数据端口实际发起 TCP 连接，返回状态、耗时及观察时间。不能推断完整业务健康 |

[启动器](../tools/live.py) 复用 [诊断服务](../servers/network_diagnostics.py) 的工具实现，仅对本机持续运行的实例设置描述、参数、HTTPS 和认证。网关保持 full 与显式首次信任。服务端不接收任意目标 URL、主机、端口或路径。上游证书仅传给本轮 C 网关，不修改系统信任库。单次启动的本地证书有效期 365 天，超长期运行需在到期前重启。

## 状态、证据与定义变化

`$HOME/.local/state/mcpguard-live` 是默认私有目录，权限 0700。三份令牌文件权限 0600，仅在本机私密界面使用，不要投影或提交。选择 `--state-dir` 新建另一套环境会产生不同的令牌和授权库。保留的 pins.sqlite 与 routes.sqlite 分别存放工具批准值与路由控制状态。current.json 在本次启动成功后出现，包含进程、代际及运行目录，正常退出时移除。异常断电时文件可能残留，应通过管理状态核实。

每个 run- 目录独立保留 session.json、gateway.jsonl、upstream.jsonl 和启动定义快照。上游 mcp.server.receive 的 trace_id 与网关一致，parent_span_id 对应实际发出的上游跨度，attributes.observation 保存已执行的测量结果。目录查询不会生成业务测量。没有自动清理旧运行目录的机制，长期使用请按本地数据保留要求管理磁盘空间。

如需验证定义变化，先正常关闭第一版，再用同一状态目录执行 `make live LIVE_ARGS='--revision 2'`。第二版只修改 diagnostics__probe 的描述及 node.maxLength，长度上限从 48 改为 16，允许节点仍只有 gateway。客户端重新发现目录或发起调用后，网关会执行实际预检。未批准的工具可能在目录里消失，已缓存工具名的客户端调用也可能收到 403。管理员核对变化后批准**实际待审摘要**，等待控制代际和票号确认应用。此前已经结束的请求不会自动重发，需由客户端提出新任务。若保留第二版，下次仍需传入 `--revision 2`。恢复第一版同样需要核对当前批准状态。

`/evidence` 中的 experiments.live_definitions 只是本次启动定义快照。当前值来自工具服务正在使用的定义，前一版仅在已批准摘要与内置版本定义及路由绑定吻合时显示。运行时真正的待审状态以 `/pins` 为准。脚本中的摘要复核仅用于展示，实际批准由 C 网关核对。

## 本轮启动器验证

- [独立构建入口](../results/zcode-20261214/service/make-live.sh) 在 WSL 私有副本中安装离线锁定依赖，执行带独立端口和状态目录的 `make live`。检查管理端资源与构建产物、代际、登记请求以及停止时的端口回收。[启动结果](../results/zcode-20261214/service/make-live.json)显示一次目录登记和零次自动工具调用。该检查记录的是当时的编译输入，页面交互另行验收。
- [HTTP 集成测试](../tests/integration/live_service.py) 通过脚本驱动真实服务，分别使用现代入口与兼容入口。[第二轮结果](../results/zcode-20261214/service/trial2/verified.json)覆盖错误凭据、未授权直连、重复启动、端口冲突、目录隐藏、拒绝、只读限制、审批后新调用及重启。该项使用脚本客户端，ZCode 模型验收另行记录。
- 需要新的独立测试时，先构建并设置 BUILD_DIR。输出路径必须不存在。

~~~bash
python3 -B tests/integration/live_service.py "$BUILD_DIR/mcpguard" "results/live-check-$(date +%s)"
~~~
