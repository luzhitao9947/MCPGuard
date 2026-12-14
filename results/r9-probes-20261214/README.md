# R9 运行器短窗证据

**VERIFIED · 功能探针与监督预演。** 两窗使用冻结的 Release `0b139d254eb41e606eb381405d78f47c4b37f71801f28375942dcffc7706449d`，来自 [R4 构建记录](../r4-build-20261214/Release.sha256)。[预声明](../../docs/r9-protocol.md)和[运行说明](../../docs/r9-run.md)给出了正式窗条件。两次短窗彼此独立，均未进入四小时样本。

| 指标 | [12 秒功能探针](probe3-replay.json) | [60 秒监督预演](supervision2-replay.json) |
|---|---:|---:|
| 计划 / 实发 | 24 / 24 | 120 / 120 |
| 正确业务结果 | 16 | 80 |
| 正确安全拒绝 | 4 | 20 |
| 首帧取消与同一连接 EOF 匹配 | 4 / 4 | 20 / 20 |
| 上游实际请求，不含建档 | 40 | 200 |
| 快目录进入时慢调用仍在执行 | 3 / 4 | 19 / 20 |
| 接收端 OTLP POST 正文字节，含建档 | 63,135 | 305,367 |
| 生成 / 确认跨度，含建档 | 175 / 175 | 847 / 847 |
| 关键生成 / 确认跨度，含建档 | 22 / 22 | 102 / 102 |
| 初始 / 排空后网关 FD | 17 / 17 | 17 / 17 |
| 单调计时秒 | 12.000101118 | 60.000113493 |

监督预演的 [3 个检查点](supervision2/capture/timeline.jsonl)分别记录 0、60、120 次实发。两个独立的运行时检查核对了网关与运行器 PID、父子关系、启动时钟及网关映像。第二次读取时 60 次实发的 427 条已生成跨度中有 420 条已确认，窗口结束后全部闭合。对同一用户独占锁的非阻塞竞争返回 1，未启动第二个工作负载。观测到的最大文件分配量为 1,585,152 字节，记录的是检查点采样值。Linux 实验、验证、监督进程和 shell 等待退出码均为 0。

Windows 工具层对两个成功短窗的长命令均返回 1。60 秒预演另存了 [Linux 启动器退出码](supervision2/launcher-exit.txt)、[等待退出码](supervision2/wait-exit.txt)、[内部收据](supervision2/capture/exit.json)和[后续 WSL 原生只读检查](inspect-native.json)。后续原生检查显式捕获到 `$LASTEXITCODE=0`。外层命令返回 1 的原因未确定。Linux 与 Windows 对同一预演文件的离线复算一致。

## 中止记录

* [probe1](probe1/experiment.log) 的早期 R2 二进制缺少 R4 的预算计数。建档后停止，不推定缺失计数为零。
* [probe2](probe2/experiment.log) 发现原 L0 同步模式的一个 socket 条件不适用。异步导出启用后，探针记录到 3 个 socket 描述符，TCP 连接表中只有一个本机监听器。新夹具核对所有描述符身份和 TCP 表。原 L0 文件保留。
* [supervision](supervision/capture/experiment.log) 在端口就绪前超过了辅助函数的 5 秒启动等待，没有发出业务请求。下一次使用全新目录和 `MCPGUARD_TEST_STARTUP_SECONDS=45`，保持实验时钟、投放和所有验收条件不变。

## 命令

本次在 WSL 的独立 ext4 临时目录中执行。网关和源目录只读，复核前将结果复制到这里。存档里的 `*.txt` 工作目录是本机历史定位信息。以下为等价复现命令，须在冻结源码根下运行并指定外部候选。

```bash
sha=0b139d254eb41e606eb381405d78f47c4b37f71801f28375942dcffc7706449d
test "$(sha256sum "$binary" | cut -b1-64)" = "$sha"
export MCPGUARD_TEST_STARTUP_SECONDS=45
for seconds in 12 60; do
  parent=$(mktemp -d "$HOME/.cache/mcpguard/r9-probe-XXXXXX")
  nice -n 12 python3 -B -m tools.r9_supervise probe "$parent/capture" "$binary" --gateway-sha256 "$sha" --seconds "$seconds"
  python3 -B -m tools.r9_receipt "$parent/capture" --gateway-sha256 "$sha"
done
```

以下命令使用已归档的短窗进行独立校验。第三条重算摘要后校验 [14 份损坏副本](counterexamples.json)，每份都被拒绝。最后一条须[拒绝功能窗冒充正式窗](short-rejected.log)。

```bash
proof=results/r9-probes-20261214
python -B -m tools.r9_receipt "$proof/probe3" --gateway-sha256 "$sha"
python -B -m tools.r9_receipt "$proof/supervision2/capture" --gateway-sha256 "$sha"
python -B tests/integration/r9_counterexamples.py "$proof/probe3" --gateway-sha256 "$sha"
python -B -m tools.r9_receipt "$proof/probe3" --gateway-sha256 "$sha" --require-formal
```
