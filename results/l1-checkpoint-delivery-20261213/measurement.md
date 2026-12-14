# L1 / L9 投放记录异步检查点

`tests/integration/l1_capacity.py` 新增可选 `--checkpoint-offers N`，显式值为 1–35,000。使用时每个策略会生成 `requests.jsonl`。到达线程与 HTTP 线程仅登记已经有结果的行，包括未能发送的调度、容量记录。单个工作线程交换待写列表，在锁外逐行追加、flush 和 fsync。上轮还在写入时，新到达结果积累至下一次交换，未形成多份排队写任务。退出时先等客户端结束，排空最后一批，再将检查点按 ID 与 `requests.json` 对账。检查点没有事后加入的 `phases`，其余字段均须一致。遇到写入失败或对账失败，该次窗口不能产生通过清单。

## 实测

在 WSL 的 `/dev/shm/l1-checkpoint-663dVe` 使用独立网关副本，入口和副本二进制 SHA-256 均为 `345fd8b5ed4ac84cddf589a070df306c9231458397b777cc8d0131eb082503af`。所有回环、临时文件和测试中间输出均在 tmpfs，使用 `TMPDIR=/dev/shm`、`nice -n 19` 与 `ionice -c3`。只将约 244 KiB 的证据复制回结果目录。该同步屏障验证投放与写入的独立性；tmpfs 结果不能证明断电持久性或真实磁盘性能。

- 第一次同步停在 `fsync` 入口，文件中仅有 ID 0。同步尚未放行时，网关后的真实合成上游陆续收到 ID 1、2、3。8 个请求均正确，实际只有一个写线程，7 次同步，最大合并批次为 2 行。 [事件和汇总](checks/report.json)
- 独立窗口将一个过期计划项与三个同时到达的慢请求放在一个客户端槽位下。一次调度漏发、两次容量漏发及一次成功全部进入检查点，网关只见一次业务投放。 [逐行原始记录](checks/misses/branch/requests.jsonl)
- 强制第一次 fsync 报错时，错误由测试入口收到，窗口未生成验收清单。缺行、重行、改值和尾行截断均被拒绝。超过 35,000 次的计划在分配前拒绝。区间值 0 和 35,001 均以 2 退出。 [测试记录](checks.log)
- CLI 完整安全模式、阶段审计和间隔 2 的新回环记录了 6 次投放，包括 5 个语义成功和 1 次收到进度后的主动取消。原始日志按 ID 对照最终行全部吻合。默认不启用时，两个真实业务请求成功，未产生 `requests.jsonl`。 [完整安全模式](full/manifest.json) · [默认模式](off.log)

```bash
TMPDIR=/dev/shm nice -n 19 ionice -c3 python3 -B tests/integration/l1_checkpoint_delivery.py ./mcpguard --output checks
TMPDIR=/dev/shm nice -n 19 ionice -c3 python3 -B tests/integration/l1_capacity.py ./mcpguard --output full --policies branch --rates 6 --checkpoint-offers 2 --phase-audit --full --mix fast catalog stream cancel slow --require-complete
```
