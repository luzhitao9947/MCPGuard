# R3 功能对照与冻结身份

单路上游被屏障占用，另一路有两个槽，队列等待上限 500 ms。先完成一次至少 720 ms 的慢工具调用，再完成一次双路目录，随后按相同顺序发送慢工具、目录和快工具。三个目录都达到排队时限。快工具与目录是否提前执行由测试上游收到的请求 ID 和客户端实际响应核对。

| 策略 | 快工具在目录超时前完成 | 最终超时的目录已派发快分支 |
|---|---|---:|
| disjoint | 否 | 0 |
| branch | 是 | 1 |
| adaptive-branch | 是 | 0 |

对照揭示两条边界。只剩一个空槽时，候选为先到的目录保留该槽，普通调用继续等待。历史短样本之后出现突发长尾时，候选提前派发了一个最终超时的目录分支。实际网络回环还验证了冷启动、合法提前准入、全局名额保护、排队期间借用释放的富余槽、客户端断开、主体与租户限制、配置换代撤销以及指纹变更隔离。见 [Release](Release-controls/report.json) 和 [ASan/UBSan](Debug-controls/report.json) 的 8 个屏障场景和另外 3 个场景。

完整安全冒烟使用双主体订阅、取消和流式读取，每臂 10 条计划、8 个正确结果、2 个主动取消、8 次预检、20 次实际派发。它使用单独种子，判据为空。[原始表](smoke/observed.json)和[逐臂清单](smoke/manifest.json)可离线核对。

## 时间边界与复现

首次临时构建位于 WSL tmpfs，空闲后目录消失。持久目录重建时核对了同一份 [312 个输入的摘要](source.sha256)，以持久构建的 [Release 和 Debug 身份](frozen.sha256) 为本次证据。早期夹具在目录入队后立即投放快工具，两次到期没有可靠间隔。[首次断言失败](Release-first-failed.log)后，定向诊断记录了 [disjoint 的快工具排队超时 503](first-diagnostic.log)。功能夹具对三臂统一增加 150 ms 投放间隔，记录实测间隔和错误详情。[夹具差异](fixture-change.txt)与[实际验证脚本摘要](validation.sha256.txt)单列。C、正式负载和[预声明](../../docs/r3-admission.md)保持冻结。

源码由主仓库提交 ff6806e09f4baee13ba1fa3eda9d14f6c05f290f 的 CMakeLists.txt、src、include、tests、agents、configs、servers、tools 构成，覆盖该次 R3 的 src/net/proxy.c、include/proxy.h、tools/r3_paired.py、tests/integration/r3_admission.py，另加 docs/r3-admission.md。要还原输入清单中的初始夹具，可在单独副本上对 fixture-change.txt 反向应用。功能验证使用修订夹具，运行时未加入其他研究方向的并发修改。完整编译环境见 [environment.txt](environment.txt)。

~~~sh
cmake -S . -B Release -DCMAKE_BUILD_TYPE=Release
cmake --build Release --target mcpguard -j1
cmake -S . -B Debug -DCMAKE_BUILD_TYPE=Debug -DMCPGUARD_SANITIZE=ON
cmake --build Debug --target mcpguard -j1
python3 -B tests/integration/r3_admission.py Release/mcpguard --output Release-controls
ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1 python3 -B tests/integration/r3_admission.py Debug/mcpguard --output Debug-controls
python3 -B tools/r3_paired.py verify results/r3-admission-20261214/smoke
~~~

原始 [运行命令](execute-r3.sh)含测量机器的临时绝对路径，用作溯源。独立复现需使用新目录和本次构建的真实 SHA-256。正式配对由 tools/r3_paired.py 的 measure 子命令启动，verify 子命令只读归档。
