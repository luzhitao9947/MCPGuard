# R5 外部采样基线与开发集结果

当 OTLP 第一跳已经丢失整条链路，第二跳的采样规则还能保留多少条可定位的故障？在本机撤销开发切片中，五条到达采集端的链路里有三条故障。两种外部规则在 8,192 字节或 16 个跨度的上限下都选中了这三条。冻结 O7 定位正确两条，第三条的拒绝发生在网关，O7 归到了受保护的上游。另五条未确认交付的请求仍计入分母。本次测量用于检查采样机制、预算和归因边界。

## 同一输入上的两个选择器

**UniSage 的纯追踪分支**最接近这里的选择问题。作者在[论文 v3，第 III-D 节公式 1](https://arxiv.org/pdf/2509.26336v3)中定义路径和行为罕见度。其[主程序](https://github.com/zhouruixingzhu/UniSage_Sampling/blob/0175dc55bb77606204b09dc751035765b81976eb/UniSage.py#L220-L253)在没有异常排名时单独使用这项分数。这里独立实现该分支，命名为 `unisage-edge`。完整 UniSage 还利用日志、指标、异常服务排名和跨模态传播，当前 OTLP 输入不具备这些信号。[作者的数据库说明](https://github.com/zhouruixingzhu/UniSage_Sampling/tree/0175dc55bb77606204b09dc751035765b81976eb)列出 Online Boutique、Train Ticket 和 AIOps21 的外链下载方式，未下载或运行其原始工作负载。

- 按[作者的时延计算](https://github.com/zhouruixingzhu/UniSage_Sampling/blob/0175dc55bb77606204b09dc751035765b81976eb/sampling.py#L89-L128)，历史每种操作计算原始跨度时延的均值和样本标准差，标准差下限为 10⁻⁶。当前链路同一操作的多次执行先取均值，再计算相对历史的绝对标准分数，取跨操作最大值 z。时延分数为 `1 / (1 + exp((5 - z) / 2))`，无可比操作时为零。本实现统一使用微秒。
- 按[路径构造与相似度](https://github.com/zhouruixingzhu/UniSage_Sampling/blob/0175dc55bb77606204b09dc751035765b81976eb/sampling.py#L131-L237)，将每条从根到叶的路径转成服务与操作的集合。当前只有网关一个埋点服务，集合元素可简化为跨度名称。上游目标名不代表发出该跨度的进程。路径分数为 `tanh(1 - max Jaccard)`，取当前与参考全部路径对中最高的相似度。一条常见路径即可使路径分数为零，即使同一请求另有罕见分支。
- [合成分数](https://github.com/zhouruixingzhu/UniSage_Sampling/blob/0175dc55bb77606204b09dc751035765b81976eb/sampling.py#L299-L306)取两者最大值，按分数和 z 降序，相同者依接收顺序。原作按份额采样，本实验把排名交给共同的整组上限规则。计划用于闭合窗口，只有窗口内已收到的组可参与排序。窗口等待、参考构建和排序成本须在系统比较中单列。

**OpenTelemetry Collector 错误尾采样**采用同一组已接收跨度。对照[官方 status_code 规则](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/575caa96947f096d4bbf8a8765b8b82186ae5aa5/processor/tailsamplingprocessor/internal/sampling/status_code.go#L24-L63)独立实现 `otel-error`。任一跨度有 OTLP ERROR 状态即入选，保持接收顺序。健康根跨度不会掩盖失败子跨度。使用[上游四组判定向量](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/575caa96947f096d4bbf8a8765b8b82186ae5aa5/processor/tailsamplingprocessor/internal/sampling/status_code_test.go#L22-L55)核对组合状态。未运行 Collector 进程。实际部署还要处理[分片、等待期限、迟到跨度和决策缓存](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/575caa96947f096d4bbf8a8765b8b82186ae5aa5/processor/tailsamplingprocessor/README.md)。

## 其他有代表性的外部方法

| 目标 | 原始工作与可见资产 | 同信息比较还需要什么 |
|---|---|---|
| 发生异常后回溯 | [Hindsight，NSDI 2023](https://www.usenix.org/conference/nsdi23/presentation/zhang-lei)按可检测的错误、时延等触发，从节点历史缓冲中回取关联轨迹。[作者项目](https://gitlab.mpi-sws.org/cld/tracing/hindsight)可定位，原始实验日志未核实。 | 需要计量每节点缓冲、覆盖时间和回取流量。接收端已经缺失的 503 组不能免费恢复。 |
| 跨跨度压缩 | [Tracezip，ISSTA 2025](https://zbchern.github.io/papers/issta25.pdf)维护跨度检索树，接收端依赖已同步内容重建。[在线与离线代码](https://github.com/OpsPAI/TraceZip)和[公开跨度数据](https://zenodo.org/records/14921120)有明确入口。 | 等额计入建树、同步、丢批重置和编解码开销。重建后再送 O7，避免把压缩字节直接视为成功诊断。 |
| 有限观测下的故障定位 | [LatentScope，KDD 2024](https://nkcs.iops.ai/wp-content/uploads/2024/09/SIGKDD_24_LatentScope.pdf)联合可观测指标与潜在根因变量做干预识别。[实现与 Dataset B](https://github.com/eBay/LatentScope)要求指标序列、候选节点、依赖图和关联关系。 | 它输出根因候选排序。增加同样的历史指标和拓扑后可单列排名任务，现有逐请求故障边界没有这些输入。 |
| 补全缺失关联 | [TraceWeaver，SIGCOMM 2024](https://pbg.cs.illinois.edu/papers/ashok24traceweaver.pdf)利用请求应答时刻和调用结构匹配缺失上下文。[原型和数据](https://github.com/Sachin-A/TraceWeaver)说明了数据和求解器依赖。 | 需要保留跨端时间记录和候选搜索代价。缺失整条请求时没有可配对的端点，推断关联需独立标识。 |
| 资源受限的观测 | [AutoSketch，NSDI 2024](https://www.usenix.org/system/files/nsdi24-sun.pdf)按查询精度需求配置有限交换机资源。[原型](https://github.com/N2-Sys/AutoSketch)面向交换机程序。 | 其统计误差目标与单请求的多标签精确匹配不同，可借鉴单独控制内存、运算和带宽的实验设计。 |

公开数据还可从 [RCAEval v2](https://zenodo.org/records/14590730) 的 735 个案例中筛选。RE1 只有指标，RE2 和 RE3 才有多源输入。服务级根因标签不会自动给出 MCP 角色拒绝、上传阶段或多分支边界真值。本次只复核了公开说明、论文和相关代码，没有将外部数据纳入本机样本。

## 本机复核

[预先记录的设计](../results/r5-dev-20261214/design.json)固定两个预算、开发输入与规则版本。[选择器](../tools/r5_sampling.py)的接口为 `select(batches, policy, *, reference=(), byte_limit=None, span_limit=None)`。每个批次包含成功接收标记 accepted、实测正文长度 bytes 和单条 Trace 的 spans，reference 是先前的扁平跨度列表。整个 POST 装不下时跳过，继续考察下一组。字节限额和跨度限额各自独立，均无拆包、整形或二次序列化。此处输出是基于真实原始报文长度的离线选择，未新增网络流量。该规则与历史严格前缀截断不同，结果不能和历史 G、E+ 或 F 的分数直接相减。

参考来自更早的 [L1 语义采集记录](../results/l1-cancel-output-20261213/Release-semantic/collector.json)，筛选未观察到 ERROR 的 8 条链路、34 个跨度。参考和当前请求的 ID 与时间均不重叠，未使用业务标签。没有 ERROR 的健康代理标准弱于已知无故障的专用预热，且来源负载与授权场景不同。两个选择器均可访问同一份参考。窗口上限 128 个 POST、2,048 个跨度，每条至多 64 个跨度，单份正文上限 1 MiB。历史上限另为 2,048 个跨度。设当前与参考的路径总数为 P、Q，路径最长 D，路径匹配最坏工作量为 O(PQD)。上述边界控制离线输入规模，未测量独立 CPU 或 RSS。

[开发集程序](../tools/r5_development.py)校验冻结诊断器及输入摘要，排除登记请求，从[原始回执](../results/l4-revocation-gaps-20261213/diagnostic-upload/receipts.json)保留已获 200 的 5 个 POST，共 14,714 字节、29 个跨度。一次性执行全部采样和冻结 O7 诊断后才读真值。10 个计划请求中有 5 个因首跳拒收而无输出，另 2 个未被选中，显式弃判 0。两种上限下，两个选择器均保留 6,458 字节、13 个跨度，精确匹配 2/10，覆盖率 30%，故障多标签 F1 为 4/9，正常误报 0。两条健康请求均未进入诊断，无法据此判断健康识别能力。状态规则先选在途撤销，路径与时延规则先选旧凭据拒绝。两者最终集合相同。反例中，熟悉的失败与罕见的成功争夺一个名额，两者分别选择前者和后者。

在仓库根目录用 Python 3.12 执行下列两条命令。10 个定向测试通过。[测试记录](../results/r5-dev-20261214/testing.txt)及[逐组选择和诊断结果](../results/r5-dev-20261214/report.json)保留身份与不利结果。

```sh
python -B -m unittest discover -s tests/unit -p 'r5_sampling_test.py' -v
python -B -m tools.r5_development
```

该切片只用于开发。独立验证、保留集、同场 G/E+/F、实际第一跳与第二跳上限、持久化和审计上限、CPU 及内存成本仍待后续实验。两个预算来自同一窗口，不是独立重复。
