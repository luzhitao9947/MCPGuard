# L4.6 授权代际、工具撤销与 OTLP 拒收

主要指标、随机种子、两组及冻结摘要见同目录的 `preregistered.json` 与 `commitment.json`。本机 Release 在独立 tmpfs 目录低优先级顺序运行，每组只采集一次。结果目录为 `results/l4-revocation-gaps-20261213`，其 `manifest.json` SHA256 为 `1a9d2e8a22046460e4ca3a326d8eb0f831282bae5c8bcf2f0fac0b92376bd787`。

每组先登记和批准两种只读工具，并排除这一次登记。两个正在访问 svc 的请求在发布新凭据代际时收到 403。随后旧凭据收到 401，新凭据查询成功。网关再发布 svc 工具撤销，第二主体访问该工具收到 403，访问 aux 成功。每个场景分别搭配真实的 OTLP 200 和 503 回执。顺序按因果区块内洗牌，两个配置使用相同的随机 ID 与设计。O7 在隔离目录仅收到另行打乱、按白名单提取的已接收观测。真实标签与控制面回执仅供评分。

## 实际命令与中断恢复

```bash
cd /dev/shm/l4-revocation-ag8Ft9
export TMPDIR=/dev/shm PYTHONDONTWRITEBYTECODE=1
nice -n 19 ionice -c3 python3 -B tests/integration/l4_revocation_gaps.py ./mcpguard ./design trial1
nice -n 19 ionice -c3 python3 -B tests/integration/l4_revocation_gaps.py ./mcpguard ./design scored --collected trial1
nice -n 19 ionice -c3 python3 -B tests/integration/l4_revocation_gaps.py ./mcpguard ./design verified --collected trial1
cmp trial1/diagnostic-upload/blind.json verified/diagnostic-upload/blind.json
cmp trial1/diagnostic-upload/predictions.json verified/diagnostic-upload/predictions.json
cmp scored/boundary/predictions.json verified/boundary/predictions.json
```

首次运行两组网关均正常结束，事件、回执、审计及指标已写完。随后第二组的投影遇到省略可选 attributes 的合法 span，夹具因 KeyError 退出 1。原采集脚本 SHA256 为 `bf6fac38bb24e5255e640baaecd7edb285671bc3bb25535068bfd9b7eff0a285`。可用 `patch -s tests/integration/l4_revocation_gaps.py -o /dev/shm/capture-only.py < results/l4-revocation-gaps-design-20261213/capture.diff` 重建该版，已验证逐字节一致。

修正夹具后使用原回执、客户端提交顺序和原种子恢复设计分配。两次离线运行分别验证投影修复、加强的原始证据核对，均退出 0。未再次运行网关或变更 O7。三次 cmp 均一致。归档保留 verified 输出，包括与首次采集逐字节一致的 8 个原始文件。14 个清单摘要全部校验通过。对各组临时副本分别篡改在途真值、单 span 的 trace ID、未知批次数和撤销代际，reconcile 共拒绝 8/8。以后只做离线复核时给 `--collected` 传入已归档的结果目录，输出须选择独立新目录。

## 观察结果

两组各 10 次业务请求含 58 个跨度，另有登记的 7 个跨度。每组 5 个 HTTP 503 回执使 29 个跨度未获确认。剩余 5 次成功投递的业务请求中，O7 各有 4 次完全正确。工具撤销被定位为 svc 上的 policy_denied，实际拒绝发生在网关且无该次上游调用。拒收组均无输出，明确的 ABSTAIN 数为 0。全组覆盖率各为 50%，精确匹配率为 40%，F1 为 4/9。两种配置未观察到诊断准确性差异。样本很小，CLI 耗时包含进程启动，正文成本不含登记、HTTP 头和链路开销。仅用于边界覆盖。
