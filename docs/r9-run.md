# R9 运行与独立验收

窗口规则见 [R9 预声明](r9-protocol.md)。全部命令在冻结的候选源目录根部以普通 WSL 用户运行。网关二进制和辅助脚本在整个窗口内只读。使用外部构建清单确定 `binary` 和对应的 `sha`，不要把未知文件的现场摘要当成资格凭据。

## 开始前

若已有活动记录，先按下面的只读命令检查原目录。观察 PID 父子关系、boot ID、进程启动时钟、映像摘要和两次随时间增长的检查点。旧记录用于查证，不能据此向进程发信号。若存在活动窗口，继续监督该窗口。

```bash
python3 -B -m tools.r9_supervise inspect "$run"
```

候选须先通过功能、容量、安全、流式、主体和控制平面的短窗。控制面异常、订阅、MRTR、授权热发布、SQLite 冲突和遥测拒收恢复使用已有夹具。以下命令限定在新候选的独立可写测试目录，历史目录保持只读。

```bash
ctest --test-dir "$build" --output-on-failure \
  -R '^(l0\.full_fault_window|u3\.admin|s2\.authorization_publish|p3\.mrtr_registry|p7\.subscriptions)$'
```

## 短窗

以独立的 WSL 本地 ext4 目录保存结果。每次实验新建一层父目录，让监督器创建其下的 `capture`。功能窗和监督预演分别使用 12 和 60 秒，不能计入连续正式时长。

```bash
set -eu
export MCPGUARD_TEST_STARTUP_SECONDS=45
mkdir -p "$HOME/.cache/mcpguard"
parent=$(mktemp -d "$HOME/.cache/mcpguard/r9-probe-XXXXXX")
run="$parent/capture"
printf '%s\n' "$run"
python3 -B -m tools.r9_supervise probe "$run" "$binary" --gateway-sha256 "$sha" --seconds 12
python3 -B -m tools.r9_receipt "$run" --gateway-sha256 "$sha"
python3 -B tests/integration/r9_counterexamples.py "$run" --gateway-sha256 "$sha"
```

负例程序先确认输入是已完成的短窗，只在独立临时副本中修改内容，并重算文件摘要，检查语义与守恒校验能否发现不一致。

## 正式窗口

在新候选获准进入正式测量后运行。保持 WSL 调用端和监督进程持续存活，在另一终端执行只读检查。监督器持有用户级独占锁，创建独立进程组，运行器通过内核 pidfd 监控监督器。监测使用的网关状态来自本次启动的进程树。产生首个检查点后，90 秒没有进展时终止工作负载。总运行时间另含 120 秒准备及结束预算，独立校验上限 300 秒。状态收据和进程退出码均须保留。启动准备等待与计分窗相互独立。

```bash
set -eu
export MCPGUARD_TEST_STARTUP_SECONDS=45
parent=$(mktemp -d "$HOME/.cache/mcpguard/r9-formal-XXXXXX")
run="$parent/capture"
printf '%s\n' "$run"
code=0
python3 -B -m tools.r9_supervise formal "$run" "$binary" --gateway-sha256 "$sha" > "$parent/launcher.log" 2>&1 || code=$?
printf '%s\n' "$code" > "$parent/launcher-exit.txt"
test "$code" = 0
python3 -B -m tools.r9_receipt "$run" --gateway-sha256 "$sha" --require-formal > "$parent/replay.json"
```

中断时保存已落盘的原目录与退出收据。若主机断电导致没有退出收据，保留最后一个可读检查点并标记中断。原目录不可续写。验收时对照 `frozen.json`、`manifest.json`、`terminal.json`、`validation.log` 与 `exit.json`。独立验证器逐条合并计划、响应、审计、上游和 OTLP 原始正文。每条记录有字节上限，每个乱序缓冲最多保留 256 组，每组最多 64 条。上限或关联异常均会中断验证。
