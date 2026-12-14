# R7 · 跨网关的委派、决策与失败传播

**同一个外层工具错误可以对应四类内部失败。** 在两个网关和两个租户的 18 个独立工作流中，入口网关在本地拒绝了 2 次。其余 16 次委派到执行网关。2 次成功返回，14 次在外层统一表现为 HTTP 200 和 `isError`。这些失败可以来自执行网关的安全决策、工具业务错误、服务 HTTP 错误或传输中断。把外层错误也列为独立原发故障会重复计数。

## 依据和边界

[预声明](r7-protocol.md)固定了场景、种子、删失方式和评分单位。每窗使用两台本机 C 网关、四个独立主体和两套租户凭据。规划角色只可调用本租户代理，代理再使用独立凭据以执行角色调用工具。角色由确定性的本机客户端和委派服务执行。每次都携带与认证主体不一致的客户端名称和租户声明。

[归属程序](../tools/r7_attribution.py)核对受控审计通道、配置实例、租户、主体、授权与凭据代际。一个可验证委派需要同时具备入口业务 span、代理独立记录的转入和转出 span、执行网关的匹配终态。代理的转出标识重新随机生成。受信管理收据还区分普通请求拒绝和工具吊销。在本试验的单工具执行网关上，已发布并完成的撤销计数能唯一对应资源。多工具环境需要逐项撤销记录。

判定程序在独立目录接收白名单投影。故障标签、请求内容、客户响应和网关错误原因文本都留在评分侧。工具返回 `isError` 只证明其报告了业务失败，不能据此推断副作用。连接关闭只能定位响应缺失，后端故障原因仍未决。该方法依赖受控本机审计文件和委派收据，未验证来自远程不受信采集器的身份声明。

## 结果

共同任务要求整个工作流的原发位置和失败边界精确匹配。每格为正确、错误和弃判次数。旧规则直接合并多个网关的原始观测时，会同时保留传播信号与原发边界。链接对照把相同的受信请求根交给旧规则，测量归属步骤的贡献。

| 规则 | [完整 18](../results/r7-delegated-20261214-r2/complete/report.json) | [删失 16](../results/r7-delegated-20261214-r2/censored/report.json) | [关闭执行侧审计 8](../results/r7-delegated-20261214-r2/silent/report.json) |
|---|---|---|---|
| O7 平铺 | 2 / 16 / 0 | 1 / 14 / 1 | 1 / 7 / 0 |
| 既有决策位置规则平铺 | 4 / 14 / 0 | 1 / 14 / 1 | 1 / 7 / 0 |
| 既有决策位置规则加相同委派链接 | 18 / 0 / 0 | 0 / 0 / 16 | 0 / 0 / 8 |
| 委派归属 | 18 / 0 / 0 | 0 / 0 / 16 | 0 / 0 / 8 |

完整窗中，补足链接后两种方法在共同任务上持平。新增的阶段、保护资源、决策实例与外层后果也全部匹配。删失窗分别移除 4 个执行来源、4 个执行终态、4 个委派收据和 4 组执行支撑跨度。另一窗从启动起关闭执行侧审计。两组缺失实验中，委派归属没有错误健康或错误归属，代价是 **24 条工作流均无原发定位结果，覆盖率为零**。这些计数限定于本次两层调用的单原发任务，保留原始 O1–O7 定义。

## 反例和未决问题

开发首轮因目录漂移后原审批未恢复，5 条业务样本实际停在目录隔离。已保留[首轮记录](../results/r7-delegated-20261214/development/truth.json)。额外查询核对原摘要并重新审批后，[次轮](../results/r7-delegated-20261214/development-2/report.json)触发 9 类预期行为。初次完整采集又因多路目录中的待批记录中止，[异常和修正](../results/r7-delegated-20261214/amendment.md)独立保留。三次正式采集的启动证据都显示第二个入口工具首次检查时已存在待批摘要。夹具改为逐工具确认审批、逐主体确认目录，诊断和评分程序的冻结摘要保持不变。

[开发集额外反例](../results/r7-delegated-20261214/paired-loss.json)显示，终态存在时同时丢失业务调用和一条安全许可，仍可能把输出拒绝误判为目录拒绝。枚举两个开发请求的全部 13 种双支撑跨度缺失组合，冻结规则错判 2 次、弃判 11 次。[补充核对](../tools/r7_terminal_guard.py)使用本机终态的 `mcp.tool.outcome` 和 `mcp.response.commit`，使这两次保留已证实的网关位置并撤回具体阶段。该补充仅经开发集验证，完整本机终态是适用条件。端到端的独立保留实验仍沿用原冻结规则。

## 验证和复现

实测使用 WSL2 Ubuntu 24.04 和 L10 外部归档中 SHA-256 为 `0b289d0d66de0e11d6f7a449d943bbe4ca17c303fd5c42e9f7f8a3b403ca1ec1` 的 Release。350 条白名单跨度可在本地离线核对。完整、删失和关闭审计三窗分别从 236、230、64 条原始审计行选入 174、128、48 条。各窗的[主体和实例互斥性、条数与程序身份](../results/r7-delegated-20261214-r2/replay.json)通过如下命令核对。

```bash
python -B -m unittest discover -s tests/unit -p r7_attribution_test.py -v
python -B -m tools.r7_verify results/r7-delegated-20261214-r2
python -B results/r7-delegated-20261214/paired_loss.py
```

要在独立目录重建工作流，先将 `frozen` 设为匹配 L10 摘要的外部候选根目录。原实验使用 `TMPDIR=$HOME/.cache/mcpguard`，运行时数据库和凭据留在 WSL 私有临时目录。以下在仓库根目录执行。

```bash
set -eu -o pipefail
ref="$PWD/results/l10-research-gate-20261213"
(cd "${frozen:?set archive root}" && sha256sum -c "$ref/binaries.sha256")
export PYTHONDONTWRITEBYTECODE=1 TMPDIR="$HOME/.cache/mcpguard"
mkdir -p "$TMPDIR"
out=$(mktemp -d "$PWD/results/r7-new-XXXXXX")
sha256sum tools/r7_attribution.py tools/r7_score.py tests/integration/r7_delegated.py \
  tests/unit/r7_attribution_test.py docs/r7-protocol.md > "$out/freeze.sha256"
for window in complete censored silent; do
  sha256sum -c "$out/freeze.sha256"
  nice -n 19 python3 tests/integration/r7_delegated.py "$frozen/Release/mcpguard" "$out/$window" --window "$window"
  nice -n 19 python3 -B tools/r7_score.py "$out/$window" | tee "$out/$window/report.json"
done
python3 -B -m tools.r7_verify "$out"
```
