# R10 · 源码、交付包与原始数据

## 2.4 本地交付的三层文件

| 文件 | 复核范围 |
|---|---|
| MCPGuard-2.4-source.zip | Git 暂存区按原始 blob 导出。含源码、测试与小型实验数据。R3 提供配对清单和 CSV，R4 提供 48 臂汇总与独立复算程序，R5–R8 提供本轮计分所需输入，R9 提供短窗及停止记录 |
| MCPGuard-2.4-WSL2.zip | 构建树与安装入口、管理页、两个 SPDX 文件、版权文件、原始门禁日志和定向复测。安装路径见 [INSTALL](r10-install.md) |
| MCPGuard-2.4-raw.zip | 单独保存 R3 三臂、R4 四臂、R9 停止前的逐项日志。共 1,125 个内容文件，排除临时 SQLite 库和运行私有目录。R9 的采集记录在最后检查点之后还保留 33 条额外客户端响应，不计入 3,120 项结果 |

[本地清单](../results/r10-release-20261214/manifest.json)列出构建与原始包的整包摘要。[按原始 ZIP 解压复核](../results/r10-replay-20261214/offline.json)包括调度、遥测、诊断、模型和停止前缀。外层 RELEASE.json 给出三个子包摘要，避免源码包在自身内部引用自己的 SHA-256。尚未向 GitHub 发布这些文件。

## 交接锚点及外部历史归档

[发布时的路径核对](../results/r10-index-release-20261214/index.json)沿用交接提交。原有 239 项证据保留位置，新登记的 28 项证据均已进入本地源码导出清单。索引按收录前的 Git 暂存区记录，不将索引自身计入统计。文件级复核请使用源码根目录 SHA256SUMS。

2026-12-14 的交接核对以提交 [ff6806e09f4b](https://github.com/luzhitao9947/MCPGuard/commit/ff6806e09f4baee13ba1fa3eda9d14f6c05f290f) 为锚点。当日只读查询 git ls-remote --heads --tags origin main archive-20261213 时，远端主分支和标签均指向该提交。索引执行时本地 main 在该提交，本地未取回该标签。后续复核按提交号定位，避免主分支移动造成混淆。

**交接提交含 2,239 个文件，其中 1,841 个位于 results 下。** 提交内的 NEXT_TASK.json 列出 239 个证据路径，87 个可以从交接提交直接取得，61 个可在外部交付物中定位，91 个需要旧工作区的独立留存。下表中的层级描述获取方式。个别小型构建同时随 Git 快照提供。

| 层级 | 可获取内容 | 复核入口与限制 |
|---|---|---|
| 1 · Git | C11 源码、测试、说明、分析程序和精选数据 | [L1 配对清单](../results/l1-paired-capacity-20261213/manifest.json)、[L3 原判据](../results/l3-paired-delivery-20261213/primary.json)、[L8 原始报告](../results/l8-qwen25-role-claims-20261213/report.json)。交接提交的 SHA256SUMS 覆盖当时 2,238 个其他文件，修改后的工作区另行核验 |
| 2 · 构建与交付 | 2.3 正式交付 ZIP 在外部。2.4 早期研究候选以 [research-build.zip](../results/l10-qualified-20261213/research-build.zip) 随 Git 保存 | [候选检查单](../results/l10-qualified-20261213/checks.json)中的 Release 首轮 114/115、单项重测和 Debug 115/115 属于该研究候选。2.4 的 R 系列和正式发布需各自的冻结摘要与门禁终态 |
| 3 · 实验原始数据 | 四小时和八小时记录在 2.3 外部交付包的 windows 子目录。此前单独留存的中断前缀、阶段日志和监督记录按路径索引 | 未取得相应原始文件时，仅能查阅留在仓库中的结果。大型数据、模型权重和本地运行时没有随此索引发布 |

## 路径与身份

- [路径表](../results/r10-index-20261214/references.csv)逐项保留交接提交和当前 NEXT_TASK.json 中的字段名。只统计 evidence_paths 数组可得到上述 239 项。外部 61 项包括 2.3 验收快照内 36 项、正式包内 24 项、正式 ZIP 的校验旁车 1 项。另 91 项只在旧树查到，归为 EXTERNAL_TREE，示例为四小时中断前缀和原始监督日志。表中保存 152 项外部历史证据文件的 SHA-256。目录存在不能证明其中每个成员都在。
- HOST_ONLY 对应 research_build.location 的历史 tmpfs 位置和 delivery_comparison.original_exit 的原 WSL 退出文件。工具不访问这些绝对路径。可改读 [L7 的源清单](../results/l7-export-init-20261213/source.sha256)与 [L3 实验清单](../results/l3-paired-delivery-20261213/manifest.json)。后者记录实验文件，无法替代原始进程退出凭据。旧 L3 综合判据保持 null。历史 PID 和 boot ID 用于溯源，不能用于当前机器的启动、停止或恢复。
- [分组表](../results/r10-index-20261214/result-groups.csv)按一级结果目录分列锚点、当前提交与 Git 暂存区的文件数。HEAD 表示提交内存在，INDEX_ONLY 表示暂存区新增，WORKSPACE_ONLY 只在本机工作区可见。项目默认忽略新 results 文件。快照生成时 R1、R3、R5、R7 的四条新增 evidence_paths 均为工作区文件。更新数据索引时只枚举工作区一级目录，不扫描运行中实验的原始内容。R4、R9、最终门禁的状态以最新独立终态为准。

## 外部交付清单

下表给出旧工程 deliverables 下的文件名和本次核对值。文件所在机器的路径不能充当下载地址。四个归档均与各自的 SHA-256 旁车匹配。另有三个较早快照仅比对本机固定摘要，详见[机器可读索引](../results/r10-index-20261214/index.json)的 LOCAL_PIN_MATCH。未取得外部文件的克隆可跳过该项并保留缺失标记。

| 外部 ZIP | 字节 | SHA-256 |
|---|---:|---|
| MCPGuard-2.3-release.zip | 63,341,570 | e665e9d1054e11e857b26ea2f684c65f73b9d96d771d8458dbde0b1b0707cf42 |
| MCPGuard-Long-Horizon-research-results-20261213.zip | 22,229,270 | f7aea811297e96c86918cdf852f4bd2ac24489b4edd1fc3ebfa36197a08a327e |
| MCPGuard-Acceptance-and-Research-20261213.zip | 85,610,291 | 3f3ede37bda84a84b00e3dea95cdd5b621ac854d334854947a4c7dd8baba8b17 |
| MCPGuard-Long-Horizon-research-snapshot-20261213.zip | 4,972,881 | e314a9dbef00d8df1fcfd9f234847803467d476822b6c4a6608f8c17a53b2334 |

最终研究 ZIP 的 2,239 个路径及 Git blob 标识与交接提交逐项一致。组合 ZIP 中的正式包和研究包分别按内嵌字节核对。2.3 正式程序的 SHA-256 以 197d9da8 开头，安装入口以 ddf33c5b 开头。历史四小时、八小时使用独立的 5d25390a 构建。两个窗口的 checkpoint.json 状态均为 completed，分别记录 2,073,600 和 4,492,800 个计划项。这里核对身份和总数。客户端漏发、传输错误和主动取消仍留在统计中，不能把该数量解读为语义成功或生产容量。

## 更新

本地需有交接提交及其 Git 对象。以下两条命令按是否提供旧工作区选用，均要求新的输出目录。若克隆未携带 results 数据，工具仍可根据历史 Git 对象做锚点检查。仓库历史过浅且缺少交接对象时，需先取得该提交。

~~~sh
python -B tools/r10_index.py results/r10-index-offline
python -B tools/r10_index.py results/r10-index-refresh --external-root ../MCPGuard
~~~

第一种方式将外部文件标为 NOT_SUPPLIED。第二种方式只核验列名归档和交接清单中的小型旧证据，不存在的归档显示 MISSING，摘要不符则停止。签入精选文件或更新 NEXT_TASK.json 后重新生成，检查[输出摘要](../results/r10-index-20261214/manifest.json)和 index.json 中的 head 与 next_task_sha256。新发布包的身份由对应正式门禁登记，历史锚点保留原样。
