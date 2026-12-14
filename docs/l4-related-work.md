# L4.2 诊断感知遥测的相关工作与公平对照

核对日期为 2026-12-13。研究问题是，当网关遇到采集端拒收、记录缺失和并发故障时，同一组内存、磁盘与发送额度能支持多少次正确的故障边界定位。每个评价单元对应一次网关请求，允许它有多个失败分支。分支观察到的失败、仍可竞争的解释、上游是否执行写入分别记账。

已有工作已覆盖诊断驱动采样、按跨度选择、回溯采集和跨跨度压缩。最接近的 UniSage 从链路和日志联合诊断中选择保留对象，AutoScope 利用代码结构压缩单条链路。MCPGuard 可以检验的差异在于，在有界在线导出链路内，利用可信请求归属、分支、提交阶段和授权结果选择字段，是否能在接收不完整时提高多标签定位质量。这个差异仍需同预算实验验证。 [UniSage v3](https://arxiv.org/abs/2509.26336v3) · [AutoScope 作者稿](https://zhihan-jiang.com/files/TOSEM2026/AutoScope.pdf)

## 采样、压缩与资源模型

表中“可比较”指具备搭建同任务对照的条件。实验环境和算法陈述取自链接中的一手材料。公开仓库与数据的核对限于可读代码、文件目录或发布说明，本文没有复跑外部系统。标注“摘要”的条目只采用其摘要和出版页能确认的内容。

| 工作与问题 | 假设、输入和输出 | 资源模型与原实验环境 | 对 MCPGuard 的作用、局限及复现条件 |
|---|---|---|---|
| Dapper，如何低成本跟踪分布式请求 | 通用通信库可传播上下文。由 RPC 和应用标记构成带父子关系的跨度树 | 在 Google 生产系统中采样，用共享埋点减少开销 | 可复现头部均匀采样作简单对照。原始生产流量未核实公开；采样时还看不到迟到的工具错误。 [Google 技术报告](https://static.googleusercontent.com/media/research.google.com/en//archive/papers/dapper-2010-1.pdf) · [OpenTelemetry SDK 采样定义](https://opentelemetry.io/docs/specs/otel/trace/sdk/)|
| OpenTelemetry Collector，如何在收到跨度后按错误、时延和预算决策 | 同一 Trace 的跨度应汇聚到同一实例。按 Trace ID 分组，基于策略输出被选中的链路 | 处理器在内存中等待决策，配置决定等待时长、并存链路、速率及字节限制。官方实现，未引用外部性能数值 | 可比较规则型尾采样，但必须计入进入 Collector 前的流量和等待内存。记录分片、迟到跨度及决策缓存参数。 [官方策略和约束](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/processor/tailsamplingprocessor/README.md) · [配置源码](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/main/processor/tailsamplingprocessor/config.go) |
| Sifter，如何保留少见执行路径 | 由到达的链路学习常见行为的低维表示，对解释能力较差的链路赋予更高抽取概率 | 包含建模、推理和样本存储成本。SoCC 2019，HDFS 等链路回放 | 可比较结构稀有性规则。低频健康请求与高频故障需单独分层。原训练数据与可执行版本未核实，规则近似不能冠以原算法名称。 [发表记录](https://www.microsoft.com/en-us/research/publication/sifter-scalable-sampling-for-distributed-traces-without-feature-engineering/) · [论文 §7](https://vaastavanand.com/assets/pdf/lascasas2019sifter.pdf) |
| Hindsight，如何回溯罕见故障 | 本地缓冲保留最近历史，错误或 SLO 触发后回取关联链路。触发需要早于记录被覆盖 | 计入本地环形缓冲、元数据索引、触发协调和回取传输。NSDI 2023，HDFS、DeathStar 社交网络和 MicroBricks | 可实现同窗口的“先缓存再按错误回取”对照。跨主机协调具有额外成本；已核实作者指向的项目页，未取得原实验日志。 [论文 §6](https://www.usenix.org/system/files/nsdi23-zhang-lei.pdf) · [作者项目](https://gitlab.mpi-sws.org/cld/tracing/hindsight) |
| Astraea，哪些埋点值得开启 | 在线贝叶斯学习和多臂老虎机从历史跨度时延变化估计埋点效用，输出逐跨度采样概率 | 探索率、运行时决策和埋点采集成本。论文比较 Train Ticket、Social Network、Media 等工作负载 | 可按相同预热、探索和调参代价复现性能定位子任务。低时延方差的授权拒绝可能缺少其学习信号。源码仓库提供部署和示例，原始运行记录未复核。 [论文](https://zaoxing.github.io/papers/2024/IC2E24_Astraea.pdf) · [作者代码](https://github.com/ai4cloudops/Astraea) |
| UniSage，如何选择对诊断有用的链路和日志 | 将分析相关性与罕见性结合，对 Trace 和日志分别按预算保留，利用两类数据的关联 | 主要按模态设置保留比例，另测运行开销。作者 v3 预印本使用 Train Ticket、Online Boutique、AIOps21 | 最接近的采样对照。已核实 `sampling.py` 的时延、拓扑、异常分数和排序操作。数据通过仓库外链接分发，尚未核实数据压缩包。公平比较需给两边同种输入、相同历史窗口和可用时间，并计算日志开销。 [论文 §III–V](https://arxiv.org/pdf/2509.26336v3) · [实现](https://github.com/zhouruixingzhu/UniSage_Sampling/blob/main/sampling.py) · [数据说明](https://github.com/zhouruixingzhu/UniSage_Sampling) |
| AutoScope，删减跨度后如何保留执行结构 | 将静态控制流与动态跨度对齐，从支配跨度集合选择代表并重建结构 | 静态分析、结构保留底线与重建开销。作者稿使用 TrainTicket、SocialNetwork | 只在拥有等价代码信息时可复现原设定。对外部工具可比较保留父子骨架的消融组，显式标记推断关系。极紧预算可能容不下完整骨架。原实现与完整数据尚未核实。 [作者全文 §4–6](https://zhihan-jiang.com/files/TOSEM2026/AutoScope.pdf) |
| Tracezip，如何减少重复字段的传输 | 两端共享并增量更新跨度检索树，利用跨跨度重复性传送压缩表示并重建 | 树状态、增量更新、编解码 CPU 和传输字节。ISSTA 2025，Train Ticket、中间件及 Alibaba 数据 | 可在相同输入上比较无损编码。把字典同步、重置和首次发送计入成本，并验证丢批后能否重建。仓库有在线、离线实现及数据说明。 [论文](https://zbchern.github.io/papers/issta25.pdf) · [作者代码与样例](https://github.com/OpsPAI/TraceZip) |
| AutoSketch，如何把查询精度约束转成遥测资源配置 | 输入查询及精度目标，选择近似计算结构和参数，生成交换机程序 | 交换机内存、算术资源、带宽与准确度。NSDI 2024，Tofino 环境 | 可借鉴成本约束和精度前沿。复现硬件代价依赖特定 SDE，不能把计数草图的精度直接换算为逐请求定位率。 [论文](https://www.usenix.org/system/files/nsdi24-sun.pdf) · [原型](https://github.com/N2-Sys/AutoSketch) |

## 多故障、不完整观测与 Agent 基础设施

| 工作与问题 | 假设、输入和输出 | 资源模型与原实验环境 | 对 MCPGuard 的作用、局限及复现条件 |
|---|---|---|---|
| Progressive Network Tomography，有限观测如何区分多个并发故障 | 给定拓扑和路径成败反馈，按后验概率或近似中心性选择下一条测量路径 | 探测次数与组合推断开销。INFOCOM 2021，在真实拓扑上数值实验 | 可借鉴“不同故障集合产生同一观测”的不可识别性检查。主动探测拥有额外信息，宜独立计费及评分。已核实出版摘要，缺全文复现和原数据证明。 [IEEE 出版页](https://ieeexplore.ieee.org/document/9488893/) |
| TraceRCA，如何定位可疑服务 | 正常与异常链路经过的服务集合支持对比。输入多条链路，输出服务嫌疑排序 | 链路异常检测、集合挖掘和排序。IWQoS 2021，开源基准与生产系统 | 可复现服务排序子任务，需保留健康对照的采集成本。单服务 Top-1 与一次请求的多边界 Exact Match 各自报告。依据出版摘要，生产原始样本未复核。 [IEEE 出版页](https://ieeexplore.ieee.org/abstract/document/9521340) |
| TraceWeaver，父子上下文缺失时如何重建请求 | 起止时间、调用图和时序分布能约束候选匹配。输出推断出的跨度关联 | 候选搜索、统计估计与冲突求解。SIGCOMM 2024，DeathStarBench 和 Alibaba 样本 | 可在遮挡真实关联的独立子集上评估重建误差。作者仓库提供代码和 Jaeger 数据，部分需 Git LFS，求解器依赖 Gurobi 许可。推断边不得用于授权或确认写入结果。 [论文](https://pbg.cs.illinois.edu/papers/ashok24traceweaver.pdf) · [复现材料](https://github.com/Sachin-A/TraceWeaver) |
| TraceElephant，哪些 Agent 和步骤应对任务失效负责 | 步骤输入、上下文和输出能够改善归因，输入执行轨迹，输出责任位置 | ACL 2026，多 Agent 系统和可复现执行环境。轨迹存储与模型推断成本另计 | 可比较减少可见字段对工作流归因的影响。原始上下文受隐私约束，固定同一可见字段集。论文和代码说明已核实，外链数据未下载、模型未运行。 [论文](https://aclanthology.org/2026.acl-long.912/) · [作者仓库](https://github.com/TraceElephant/TraceElephant) |
| OpenTelemetry GenAI 与 MCP，如何跨组件解释工具调用 | MCP 方法、调用身份、状态及流式交换映射为跨度、属性和事件 | 公开语义约定，MCP 文档处于 Development。字段长度、基数和隐私影响实际代价 | 可逐字段核对语义。固定版本并使用脱敏后的受控标识，停留在协议证据层。 [GenAI 语义库](https://github.com/open-telemetry/semantic-conventions-genai) · [MCP 约定](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/mcp.md) |
| MCP 授权和 agentgateway，代理如何控制可信身份与后端访问 | 在受保护的 HTTP 服务校验凭据适用范围，网关策略决定工具可见性和调用权限，并导出运行信号 | MCP 2026-07-28 规范与开源代理。认证、策略、连接池、指标和访问日志都计入系统成本 | 仅在对齐认证、映射、协议版本、连接复用和日志后可比较代理路径。现有本机主体配置与标准 OAuth 资源服务器验收各有范围。未运行外部代理。 [MCP 授权](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) · [安全约束](https://modelcontextprotocol.io/specification/2026-07-28/basic/security_best_practices) · [网关源码](https://github.com/agentgateway/agentgateway) · [观测接口](https://agentgateway.dev/docs/standalone/latest/documentation/observability/) |

## 数据适用范围与项目实测锚点

- **外部拓扑与负载。** Alibaba Cluster Trace Microservices v2022 发布说明覆盖 13 天的调用图、资源和响应时间数据，可用来构造扇出、重复度和到达分布。缺少本项目请求的权限代际、SSE 提交和故障真值时，这些字段保持未知。 [官方数据说明](https://github.com/alibaba/clusterdata/blob/master/cluster-trace-microservices-v2022/README.md)
- **外部故障标签。** RCAEval 发布资料记录 Online Boutique、Sock Shop、Train Ticket 共 735 个案例。按案例划分并检查实际可用信号，避免同一次故障切片跨训练与验证。先复核服务级标签，再决定哪些案例可用于多标签场景。本次核对了出版页、作者仓库与数据发布元信息，未校验各分卷。 [论文](https://doi.org/10.1145/3701716.3715290) · [代码](https://github.com/phamquiluan/RCAEval) · [数据记录](https://zenodo.org/records/14590730)
- **原有 S8 小样本。** 在相同业务构成的 24 条请求上，结构持久化 D 和诊断持久化 E 各收到 64 个业务跨度、16 条完整 Trace，分别精确判定 0 和 16 条。E 与 Fault-trace C 都精确判定 16 条，含预热的 OTLP 请求体分别为 40,764 和 69,081 字节。F 加入本机审计后精确判定 24 条，同时多用 66,751 字节审计记录。独立 DNS/TLS 小样本的 D、E 采集端判定分别为 1/3 和 3/3。这些观察支持同时测量字段内容和资源用量，尚未建立等字节优势。 [六档数据](../results/v23-s8-retention-matrix-20261212-r2/report.json) · [传输留样](../results/v23-s8-transport-holdout-20261212/report.json)

## L4.3–L4.7 可检验边界

1. **固定诊断器。** 保留 O7 的事件和字段定义，先比较 A–G 在同一诊断器上的效应。O7 当前使用请求终态、上游调用和授权检查。其消费字段包括上游、传输结果、是否提交、是否收到响应头、上传字节、工具错误、HTTP 状态及授权决定与原因。持久化白名单和实际消费字段存在差异，例如 `mcp.transport.uploaded_bytes` 会影响无应答判断。先记录各档位实际可见字段，再把补充字段作为独立消融。 [O7 实现](../tools/o7_spool.py) · [传输判断](../tools/fault_diagnosis.py) · [序列化](../src/trace/sink.c)
2. **控制可用信息。** 候选 G 在决策时只能访问已经到达的可信、脱敏观测。不得读取注入规则、故障标签或未来事件。需要跨窗口学习的对照共享同一预热、时间截点和调参预算；加入本机 Audit 的对照需独立报告磁盘、写放大和读取耗时。若外部方案无法取得完整代码或同等输入，明确标记为机制消融。
3. **独立控制资源。** 在同一计划和相同故障种子下，分别限制跨度条数、实际序列化字节、内存、含日志与临时文件的磁盘峰值和网络发送额度。网络成本累计所有尝试，并标明统计口径为请求体或链路实际字节。OTLP 部分成功不提供每个跨度的身份，批次级拒收数单列，逐请求诊断使用采集端实际保留的记录。 [OTLP 应答语义](https://opentelemetry.io/docs/specs/otlp/) · [暂存上限](../src/trace/groups.c) · [持久化限制](../include/trace_spool.h)
4. **预先规定否证方式。** 待测假设是在同一资源上限下，保留每个失败分支的最少直接证据可以增加全部计划请求上的正确定位数。预先固定主要指标、独立保留集、最小有意义差异及业务 p99 和 Goodput 的退化上限，同时报告多标签 F1、完全匹配、覆盖、弃判、正常误报、单位正确定位字节成本与资源峰值。若改善依赖更高的预算、额外审计信号或更少的可评分请求，记录该条件和负结果。迄今没有对外部方法或 G 宣告实测优势。
