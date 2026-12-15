# MCPGuard 2.4 · 本地交付入口

2026 年 12 月 15 日课程版首先阅读[桌面端验收与控制台截图](results/landscape-20261215/README.md)。网页直接显示网关终态。离线 HTML 仅供回看，不包含登录凭据和审批写操作。学校报告和离线样稿由本机交付包单独提供，未写入工程源码。

当前分支优先看[ZCode 实时调用](docs/zcode-live.md)和[联调证据](results/zcode-20261214/README.md)。在独立工作区向 ZCode 提出任务。网页按当前网关进程的代际被动读取记录，关闭网页后仍可调用工具。下方六阶段演示和原有研究归档单独保留。

当前课程分支的起点为提交 `cb63c3e`。现场请按[网页演示指南](docs/course-demo.md)启动，在[本次验证记录](results/course-20261214/README.md)查看两轮独立证据。下文的正式 2.4 研究发布及其归档保留当时版本。

请先读[发布说明](docs/release-2.4.md)、[研究结论](docs/l10-research-findings.md)与[协议矩阵](docs/protocol.md)。[交付清单](results/r10-release-20261214/manifest.json)给出实测版本身份和独立归档摘要。[数据索引](docs/r10-data-index.md)区分随源码提供的证据和外部留存。

在解压后的源码目录执行以下命令。Python 3.12 可直接运行，数据核算不需要启动服务或下载模型。

~~~sh
sha256sum -c --quiet SHA256SUMS
python3 -B -m tools.r10_replay
~~~

如有独立解压的本轮原始数据，将第二条命令改为 `python3 -B -m tools.r10_replay --raw ../raw`。详见[组合包说明](docs/r10-unpack.md)与[安装方法](docs/r10-install.md)。用户取消了长窗要求。已完成的 12 秒和 60 秒探针各有终态，停止前核验的 3,120 个请求只代表该段日志。没有跑满四小时。

## 2026-12-13 交接时的研究复现包

这是研究复现包。包内有工作区源码、独立构建的 2.4 研究候选、实测时的冻结输入和 Linux 网关、原始记录、图表和核验脚本。四小时和八小时长窗与正式 2.3 交付物单独存档。实验进程不会随此压缩包迁移。请勿依据包内旧 PID 启动或停止任何进程。

初次接手请先读[七个研究问题与结论](docs/l10-research-findings.md)，再对照 [NEXT_TASK.json](NEXT_TASK.json) 确认当前状态。研究候选的[独立构建归档](results/l10-qualified-20261213/research-build.zip)含受测源码、Release、Debug、安装入口和前端。其 [检查单](results/l10-qualified-20261213/checks.json) 分列首轮与重测。一次本机 HTTPS 凭据用例出现证书校验失败，原程序独立诊断和单项 CTest 均通过，首轮原因未确定。保留首次日志，未关闭证书校验。

先阅读[网络程序设计报告](docs/long-horizon-network-report.md)。正式等工作量调度对照见 [L1 结果](results/l1-paired-analysis-20261213/README.md)。异步发送对照见 [L3 结果](results/l3-delivery-bounds-20261213/findings.md)。真实模型数据见 [L8 逐事件分析](results/l8-role-analysis-20261213/README.md)。L8 检查脚本的运行时身份校验依赖原机文件，包内仅提供原始输出、来源摘要和原机复核记录，不重新分发模型和原生插件。

## 先看哪几个结果

| 问题 | 观测 | 对应原始证据 |
|---|---|---|
| 同步日志会不会拖住取消清理 | 堵满 65,536 字节测试管道，旧程序等待写入，修复后上游收到 EOF，网关仍能回答指标查询 | [受控实验](results/l1-cancel-output-20261213/observations.md) |
| 目录等待会不会延长旧结果的寿命 | 350 ms 有效期遇到 420 ms 等待，修复后单页、双页和缓存命中均下发零剩余时间 | [修复前](results/l2-refresh-ttl-before-20261213/report.json) · [修复后](results/l2-l7-late-20261213/Release-ttl/report.json) |
| 异步导出是否总能保住关键组 | 同等三行上限下同步 3/3、异步 2/3，交换顺序后相同。四行对照持平 | [四对记录](results/l3-row-pairs-20261213/report.json) |
| 固定转发预算时，哪些证据有用 | 三窗每策略 60 个请求，E+ 精确 31 个，G 精确 37 个，全量或固定跨度时两者持平。F 加上 158,456 字节本机审计后精确 60 个 | [逐臂结果](results/l4-metered-design-20261213/findings.md) · [非支配前沿](results/l4-pareto-20261213/findings.md) |
| 策略检查发生在哪里 | 同一批已确认的可信网关记录，原 O7 12/20，分开表示决策位置与受保护目标后 20/20 | [独立样本](results/l4-decision-sites-20261213/report.json) |
| 收到业务负响应能否判断写入未发生 | 同样的失败回执下，上游分别写入一次和零次，两次重试均被拦截 | [受控写入](results/l7-business-error-20261213/witness.md) |

## 解压和只读复核

建议在 WSL2 Ubuntu 24.04 的 Linux 目录解压。Python 复核使用 3.12 标准库。在解压后的项目根目录执行以下命令。外层归档路径由实际位置决定。校验文件提供内容一致性检查，没有外部签名。

```bash
sha256sum -c SHA256SUMS
python3 -B -m tools.l10_snapshot --verify ../MCPGuard-Long-Horizon-research-results-20261213.zip
work=$(mktemp -d)
python3 -B tools/l1_pair_analysis.py "$work/scheduling"
python3 -B -m tools.l3_delivery_bounds results/l3-paired-delivery-20261213 "$work/delivery"
python3 -B tools/l4_pareto.py results/l4-metered-holdout-20261213-r2 "$work/frontier.json"
python3 -B tools/l10_figures.py . "$work/figures"
PYTHONPATH=. python3 -B results/l4-metered-design-20261213/recheck.py > "$work/counts.json"
python3 -B -m tools.l4_decision_sites < results/l4-decision-sites-20261213/blind.json > "$work/decisions.json"
```

[三行和四行容量的确认差异](results/l10-figures-20261213/critical-groups.svg)与[诊断结果和两跳成本](results/l10-figures-20261213/diagnosis-costs.svg)均由原始观测生成。复算的图表和 CSV 可与 `results/l10-figures-20261213` 逐文件比较。JSON 复核以解析后的内容为准，兼容不同系统的行尾。

入口文件 `NEXT_TASK.json` 和 `docs/long-horizon-progress.md` 记录原工程的进度，部分路径只在原工程可用。长窗原始 CSV、历史归档、正式发布包、模型权重、外部凭据均未收入。23-control 是三臂实验中的独立对照，后续发布修正没有追溯应用到冻结实验。

## 构建身份

[身份清单](results/l10-research-inputs-20261213/identities.json) 分别绑定 Linux 二进制、内层源包与 SOURCE.sha256。research 对应主要研究构建，metered 对应双跳试验，23-control 对应 2.3 独立维护候选。研究构建的原始 CMake 输入由撤回后加的单项 CTest 注册恢复，负载脚本来自检查点试验副本。两者均与当时清单逐字节核对。包根源码另含后续测量、验收及分析代码。内层源码代表当时构建输入，某些后加试验程序需使用包根版本。原构建路径已写入部分管理功能，换机器部署应重新编译。

研究二进制的 [SPDX](results/l10-research-sbom-20261213/mcpguard.spdx.json) 与 [Ubuntu 组件清单](results/l10-research-sbom-20261213/installed-packages.json) 覆盖直接构建依赖及本机动态链接解析，随附 41 份系统包版权说明。项目根未提供独立项目许可证，未代替作者授予额外许可。其他二进制、模型和前端依赖不在这份 SPDX 的核算范围内。

两项配对实验另附当时实际执行的完整输入，分别为 [L1](results/l10-paired-inputs-20261213/L1.zip) 的 257 项和 [L3](results/l10-paired-inputs-20261213/L3.zip) 的 296 项。冻结脚本中的绝对路径属于原实验机。程序与命令随包保存以便审查，不能直接启动归档监督脚本。正式实验退出后，L3 的原始退出码落在其工作目录，后续核对时读取的就是该文件。

用项目根代码构建定向验收，依赖见 README。Debug 可在单独目录另加 `-DMCPGUARD_SANITIZE=ON`。不应覆盖原始结果目录。

```bash
export PYTHONDONTWRITEBYTECODE=1
cmake -S . -B "$work/build" -DCMAKE_BUILD_TYPE=Release
cmake --build "$work/build" --target mcpguard l7_page_gate l7_export_init -j1
ctest --test-dir "$work/build" --output-on-failure -R '^(l1[.]cancel_output|l2[.]catalog_freshness|l7[.](late_page|export_init)|l3[.]spool_fallback|l4[.]decision_sites)$'
```

## 计量词典

- 计划投放编号和 Trace ID 区别于 HTTP 成功数。业务完成必须通过 JSON-RPC 身份与工具结果检查。主动取消单列。排队满、调度迟到、客户端槽位耗尽和传输错误分别计数。
- `collector` 中以 Trace ID 和 Span ID 联合标识跨度。UNKNOWN 是交付未被确认的账本状态。内存回退计数只表示跳过持久化。库文件和回滚日志分别计费。
- `ingress.json` 为第一跳中继入站，`egress.json` 为第二跳采集端真实收到的批次。只计算 OTLP 正文。每窗第二跳上限 24,576 字节，HTTP 头和 TCP 开销不计。审计另计，不折算成网络字节。
- 精确匹配要求同一请求的服务名和故障边界集合一致，正常样本需明确判健康。缺失输出和明确弃答都留在原始分母。多标签 F1 采用汇总 TP、FP、FN 后的微平均。跨窗口比较以独立窗口为单位。
- 未经单独验证，不将本机回环、tmpfs、旧构建或带故障注入的结果外推到物理磁盘、其他主机或生产容量。
