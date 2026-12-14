# L3 重放检查与历史源码绑定

2026-12-14，课程演示分支基于 `cb63c3ef919958a5c23c7a41351daf8365346221`。本项只验证测试和历史复核器变化，不重新运行历史实验。

## 过渡读数

[修复前记录](before.json)通过注入指标复现了旧等待谓词的提前返回。此时仅部分确认批次、字节和确认数更新，组数和跨度数仍为零。该反例表明旧判断不充分，无法据此还原历史失败发生时的具体调度。

`src/trace/sink.c` 的 `publish_spool_health` 和 `telemetry_health` 分别按字段发布和读取。组数和跨度数在 `include/trace_spool.h` 的阶段数组中排在重放字节、部分确认跨度之前。读取时可能跨越发布过程。本次等待要求同一份响应给出 3 组、12 跨度、11 部分确认、11 已交付和与 SQLite 待发记录相等的领取及重放字节。沿用四秒有界轮询，超时时报告整组预期与最后一次读数。数据库状态与最终唯一性断言继续独立执行。

## 执行与实测

WSL2 Ubuntu 24.04 在原门禁源码的独立副本中换入[本次脚本](test.sha256)，核对原始 Release 和 ASan/UBSan 可执行文件摘要。受测 C 源码身份由两个 manifest.json 的 `source_tree_sha256` 标明。下面的 `bin` 指向原门禁构建目录，`out` 指向新的空目录。

~~~sh
export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1 MCPGUARD_TEST_STARTUP_SECONDS=45
python3 -B -m unittest discover -s tests/unit -p 'l3_spool_snapshot_test.py' -v
for mode in Release Debug; do
    python3 -B tests/integration/l3_spool_stages.py "$bin/$mode/mcpguard" --output "$out/$mode"
done
~~~

三项[注入测试](unit.log)通过，覆盖旧组数与新字节并存、跨轮不完整读数和超时诊断。真实回环测试使用采集端拒收、SQLite 重启、部分确认及新请求。[Release](Release/report.json) 和 [Debug](Debug/report.json) 均通过，6 次发送尝试，4 批未知，部分确认的 3 组共 12 条、确认 11 条，最终 32 条均唯一。日志中的 `otlp_export_failed` 来自该测试预设的拒收和部分确认。每个目录的 snapshots.json、receiver.json、ledger.json 可查原始观察。

## 冻结结果

在 Windows Python 3.12 用解压后的 2.4 二进制包执行 `py -3.12 -B -m tools.r10_check <qualification> <web-admin>`。默认 Git 提交、加 `--source-root <旧源码根>` 两条路径与归档 checks.json 一致。反例显式传入 `--source-root .` 指向本轮新脚本，因摘要不符退出 1。[版本与退出记录](archive-check.json)。未改冻结摘要、历史日志或评分。
