# L6.3 / L7.3 业务负响应与受控写入

使用 2026-12-13 的独立 tmpfs 副本验证已有账本状态模型中的业务负响应见证。Release 和 ASan/UBSan 各启动独立的全安全网关、SQLite 审批及操作账本，使用固定写所有者租约。两次的工具与审批均来自本机隔离夹具，检查点由同步事件建立。

| 检查点 | 实际观察 |
|---|---|
| 第一个操作已写，回复仍被屏障阻塞 | 状态 1，合成写入计数为 1，原请求未完成 |
| 第一个操作返回 HTTP 200、`isError=true` | 同一行进入状态 4，网关请求终态为失败，传输应答已收到 |
| 再次请求相同操作 | HTTP 409；只有 `tools/list` 预检，业务调用保持一次 |
| 第二个独立操作不写入并返回相同负响应 | 两行均为状态 4，合成写入总数仍为 1 |
| 进程重启、取得新租约、再次请求第一个操作 | HTTP 409，两条终态原样保留，总写入仍为 1 |

两个操作的 `result` 内容相同，工具响应失败对应的账本 `CONFIRMED_FAILURE` 反映已收到明确负响应。要判断真实副作用是否已经发生，还要看独立的上游观测。原操作重复请求均受账本约束，未发生第二次业务派发。该见证将“写入后收到负响应”从抽象状态模型延伸到本机 C 网关。它不提供跨宿主、外部存储和不同逻辑 ID 的执行保证。

在 WSL 项目根目录，分别对 `/dev/shm/l1-join-jBuLsX/Release/mcpguard` 和 `Debug/mcpguard` 使用 `cp` 后以 `cmp` 验证独立副本。每次使用新目录，按下列命令运行。

```bash
export TMPDIR=/dev/shm PYTHONDONTWRITEBYTECODE=1 ASAN_OPTIONS=detect_leaks=1 UBSAN_OPTIONS=halt_on_error=1
nice -n 19 python3 tests/integration/l7_business_error.py "$gateway_copy" --output "$new_directory"
```

[Release 观察点](Release/observations.json) · [Release 客户端应答](Release/responses.json) · [Release 清单](Release/manifest.json) · [ASan/UBSan 清单](Debug/manifest.json)
