# 取消清理与诊断输出

在 4 小时 r2 的进程与冻结摘要核对后执行 `nice -n 19 python3 -B tools/l1_wait_sample.py --seconds 60`。约 59.8 秒、300 个时点，投放线程有 47 次等待 p9_client_rpc、13 次等待 v9fs_evict_inode，网关主线程有 39 次等待 p9_client_rpc。两个检查点之间有 1,879 次 schedule_miss、483 次 capacity_miss 和 27 次传输错误。网关标准错误指向 /mnt/e 上的监督日志。I/O 压力 full 的累计值增加约 21.49 秒。该观察只定位到文件系统等待，无法定量归因到具体日志语句。[只读采样](../l0-io-observation-20261213/one-minute.json)

## 独立反例与修复

将测试进程的标准错误连接到实际管道，收到第一帧 SSE 后写满 65,536 字节再断开客户端，检查上游 EOF 和独立指标请求。原联合构建主线程停在 anon_pipe_write，读管道前没有 EOF，指标请求超时。读出填充字节后恢复。候选删除 on_connection_close 中的同步标准错误写入，保留实时取消计数、排队取消计数及逐请求追踪。退出 Reactor 后仅在标准错误可写时输出一条汇总。管道持续满时会略过退出摘要。该调整不涉及安全审计，也没有消除所有其他路径的标准错误写入。

Release 与 ASan/UBSan 均在读管道前看到 EOF 和独立指标响应，释放管道后退出汇总为 1 次取消。另一次保持管道满直到退出，两个构建都正常退出。仅增量编译 src/net/proxy.c 并链接。结论只适用于受控管道阻塞，不能推断已运行长窗在该变更下的吞吐。[复现](pipe-original/report.json) · [Release](Release/report.json) · [ASan/UBSan](Debug/report.json)

## FD 验收

首轮 Release 关联测试 3/4，原语义测试未通过 FD 上限。两构建独立诊断均看到 12→14，新增两个描述符指向同一管道。旧测量只取前后数字，初始时点可能还有未释放的指标连接。新证据版本 2 等待主库打开并排除尚未关闭的指标连接。先完成原计划中的 catalog-0 并等待遥测排空，记录首用快照，再执行余下九个请求。计数检查仍为首用后最多 +1；另要求冷启动到首用最多增加同一条新管道的两端，首用与末次排空的描述符目标多重集完全相同。普通文件仅按文件名记录。版本 1 仍按原判据验收。独立负例覆盖替换管道和额外套接字，六份破坏副本均被拒绝。新测试两构建均为 12→14→14，8 个业务完成，2 个匹配取消，42 个唯一交付跨度。关联的 M2 取消日志、目录换代和时序控制均通过。既有 2.3 冻结候选仍持有 v1 测试，正式门禁须保留实际结果。

```bash
export TMPDIR=/dev/shm ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
python3 -B tests/integration/l1_cancel_output.py "$prior" --baseline --output "$before"
cmake --build "$b/$p" --target mcpguard -j1
python3 -B "$b/tests/integration/l1_cancel_output.py" "$b/$p/mcpguard" --output "$out"
python3 -B "$b/tests/integration/l0_semantic_lifecycle.py" "$b/$p/mcpguard" --output "$proof"
ctest --test-dir "$b/Debug" --output-on-failure -R '^(m2[.]integration|l0[.]semantic_verifier|l2[.]catalog_refresh|l1[.]timing_controls)$'
```

[初次失败](Release-related.log) · [阶段描述符](Release-semantic/terminal.json) · [v2 输入变更摘要](descriptor-input.sha256) · [Debug 定向回归](Debug-related.log)
