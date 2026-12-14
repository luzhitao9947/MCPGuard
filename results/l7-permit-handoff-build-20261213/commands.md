# L7.3 已提交写许可、迟到审批回调与授权轮换

本机 WSL2 真实网关与隔离合成状态上游。使用 L3 异步候选 Release 和 Debug 两个已编译网关，另行构建测试用动态库。动态库只加载到该测试的单个网关进程。它在第一条插入操作许可的 SQLite 语句确实返回成功且数据库处于自动提交状态后暂停工作线程。测试进程通过第二条只读连接验证数据库已可见状态 1。屏障有效期最多八秒，正常路径由 FIFO 单字节事件解除。

| 同步观察点 | 待处理审批 | 请求上下文 | 写租约 | 账本状态 | 合成写入 |
|---|---:|---:|---|---|---:|
| 旧许可已提交 | 1 | 1 | 有效 | 1 | 0 |
| 旧凭据已撤销，旧请求已返回 | 1 | 0 | 无效 | 1 | 0 |
| 新租约生效，同操作 ID 新请求等待 | 2 | 1 | 有效 | 1 | 0 |
| 迟到的许可回调及取消写回已结束 | 0 | 0 | 有效 | 5 | 0 |
| 全新操作完成后重启所有者，复核后重新授予租约 | 0 | 0 | 有效 | 3、5 | 1 |

旧请求在释放屏障前收到 HTTP 403。使用轮换后的凭据、同一主体与同一逻辑操作 ID 的新请求在释放屏障后返回 HTTP 409。新逻辑操作成功一次。重启后同 ID 再次返回 409。网关审计中每个观察请求都有唯一终态，仅全新操作包含 `tools/call` 上游跨度，其余只到达 `tools/list` 预检。完整状态记录和逐文件哈希核对记录见 [观察点](verified-evidence.json)。

执行以下命令时使用独立新目录，`$gate` 是临时目录，`$release_dir` 和 `$debug_dir` 为两个未占用的输出目录。工作区未编译进任何测试专用同步路径。

```bash
src=$(cat results/l3-async-build-20261213/source.txt)
nice -n 19 ionice -c3 cc -std=c11 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -shared -fPIC tests/integration/l7_permit_gate.c -ldl -lsqlite3 -o "$gate/gate.so"
export PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
nice -n 19 ionice -c3 python3 tests/integration/l7_credential_handoff.py "$src/Release/mcpguard" "$gate/gate.so" --output "$release_dir"
nice -n 19 ionice -c3 python3 tests/integration/l7_credential_handoff.py "$src/Debug/mcpguard" "$gate/gate.so" --output "$debug_dir"
```
