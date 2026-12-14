# L1.3 请求阶段关联与联合构建

新增 `--phase-audit`，仅在显式启用时提供每个投放的独立 Trace ID、客户端连接计时和网关审计。按 Trace ID 关联实际记录，未观测到的连接时间保持空值。客户端首条 SSE 进度和最后事件相对原计划时点计量。上游连接与首字节使用 libcurl 转移开始时点，首字节包含建立连接的时间。服务夹具在 dispatch.json 单独记录业务延迟。分支可能并行，队列、整个上游跨度和分项时长可能重叠，不直接相加。启用审计会额外产生本机 I/O。

Release 和 ASan/UBSan 中各有 10 次含多主体预检的请求、10 个 HTTP 200、8 个业务完成、2 个在进度后主动取消。每个构建的 76 个受测跨度中有 26 次安全检查、20 个上游请求、10 个网关终态。按请求、服务器、方法比对服务端记录，20/20 对应。另一个单活跃、单排队窗口向慢工具分两批各投放 3 个请求。实际 4 个成功、2 个队列满 503，两个被拒请求均无上游跨度。两个被排队请求在网关队列中分别等待约 91、92 ms。逐个请求核对了取消无最终事件、成功 SSE 最终时点、上游连接与首字节，三份清单共计 33 个文件。[复核结果](crosscheck.json)

联合构建从 L2 刷新构建复制源代码到内存文件系统，合入审批提交优化与计时夹具。构建目录记录于 [source.txt](../l1-phase-build-20261213/source.txt)。目录会在 WSL 重启时失效，构建身份见 [源清单](../l1-phase-build-20261213/source.sha256)、[Release](../l1-phase-build-20261213/Release.sha256) 和 [Debug](../l1-phase-build-20261213/Debug.sha256)。按如下命令验证，输出目录需为新建路径。两个构建各有四项直接依赖测试通过，独立两项负控制覆盖重复终态、时间字段缺失与异常索引。当前结果仅适用于低速功能验证。

```bash
export TMPDIR=/dev/shm PYTHONDONTWRITEBYTECODE=1
cmake -S "$b" -B "$b/$p" -DCMAKE_BUILD_TYPE=$p -DMCPGUARD_SANITIZE=$([ "$p" = Debug ] && echo ON || echo OFF)
cmake --build "$b/$p" --target mcpguard l7_permit_gate -j1
ctest --test-dir "$b/$p" --output-on-failure -R '^(l2[.]catalog_refresh|l7[.](credential_handoff|terminal_writeback)|l1[.]scoped_capacity)$'
python3 -B "$b/tests/integration/l1_capacity.py" "$b/$p/mcpguard" --output "$out" --phase-audit --full --rates 10 --mix fast slow stream cancel catalog --burst 2 --consumer-ms 9 --producer-ms 11 --policies branch-refresh --require-complete
python3 -B "$b/tests/integration/l1_capacity.py" "$b/Release/mcpguard" --output "$queue_out" --phase-audit --rates 6 --mix slow --burst 3 --active 1 --queue 1 --slow-ms 90 --policies branch
python3 -B -m unittest discover -s tests/unit -p l1_timing_test.py -v
```
