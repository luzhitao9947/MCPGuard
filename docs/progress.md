# 开发进度

## M1 已通过

2026-11-23，在 Windows 11 的 WSL2 Ubuntu 24.04 LTS 验收。GCC 13.3.0，libevent 2.1.12-stable，libcurl 8.5.0，json-c 0.17，OpenSSL 3.0.13，PCRE2 10.42。源文件位于 Windows 工作区，构建使用 WSL ext4。安装了缺失的 libcurl、json-c、OpenSSL、PCRE2 开发包与 Valgrind。

M1 当时的普通 CTest 与 ASan/LSan/UBSan CTest 均为 2 通过、0 失败、0 未运行。Valgrind 协议单测报告零错误。初次单测的 Base64 测试值有笔误，修正后重新运行整个套件。演示的三个请求均为 HTTP 200，搜索“闸门”命中 DOC-001。

## M2 已通过

| 最终检查 | 通过 | 失败 | 未运行 |
|---|---:|---:|---:|
| `make test` | 4 | 0 | 0 |
| `make asan`，含 ASan、LSan、UBSan | 4 | 0 | 0 |
| Valgrind，两个 C 单测和四个网关进程 | 6 | 0 | 0 |
| `make demo` | 1 | 0 | 0 |

运行 `make test`、`make asan` 和 `make demo` 时均指定 `BUILD_DIR=/home/lzt/.cache/mcpguard/build`。前述 Valgrind 使用 `--leak-check=full --errors-for-leak-kinds=definite,possible --error-exitcode=79`，六个进程均报告退出堆块为零和零错误。WSL 中的原始日志目录为 `/home/lzt/.cache/mcpguard/valgrind.y9REdc`。独立双上游集成测试在追加 HTTP chunked 和 JSON 上限边界之前也连续通过五轮。

测试确认目录合并与来源绑定、部分上游失联后的目录行为、上游超时不阻塞另一服务、SSE UTF-8 和多行分片、异常尾部断开、错误 ID、客户端提前关闭和慢读取恢复。慢读取用例只有观察到真实暂停日志、收到全部 185 条通知和最终结果才通过。两处修复分别处理了已验证事件排空、libcurl 暂停切换时提前结束且缺失最终事件的问题。


## M3 已通过

2026-11-23 在原 WSL 工作区先重跑 M1/M2，4 项全部通过。M3 后普通与 ASan、LSan、UBSan 套件均为 5 通过、0 失败、0 未运行，make security-test 单独通过。覆盖带令牌的 HTTP 请求、Unicode 兼容字符与零宽字符、防篡改指纹、重启隔离、待审指纹审批、工具移除和重新出现、异常 JSON/SSE 以及限流。首次 M3 集成失败是测试桩仍走父类处理器，覆盖测试桩的实际 HTTP 入口后通过。

Valgrind 下的 M3 集成测试包含 8 个启动或审批进程，全部报告 0 错误及 0 definitely/indirectly/possibly lost。四个进程各有 344 字节 still reachable。日志在 WSL 的 /home/lzt/.cache/mcpguard/valgrind-m3.tFvN0X。

## M4 已通过

普通与 ASan、LSan、UBSan 全套各 6 通过、0 失败、0 未运行。M4 集成测试包含 21 个显式触发的固定场景，以及内容、来源、时间窗、概率未命中的独立对照。另验证配置关闭、命中限次、请求序号及概率序列。用同种子、同请求重启两次，32 个状态逐项一致。改用不同种子，对照序列改变。

make security-test、make fault-test 分别单独通过。M3 和 M4 集成用例各连续通过三轮。M4 在 Valgrind 下的九个网关进程均报告零错误、退出堆块为零。初始 Valgrind 尝试在动态加载阶段超过默认等待时间，提高验收脚本的等待上限后通过。原始日志在 WSL 的 /home/lzt/.cache/mcpguard/valgrind-m4.5H5Edk。默认演示三个请求均返回 HTTP 200。

## M5 已通过

2026-11-24，WSL Ubuntu 24.04 上的 M1–M4 开工基线 6 项全部通过。M5 已验证 HTTP 与 MCP _meta 两种追踪载体、一致的上游父子关系、采样、JSONL 和 OTLP/HTTP。慢采集端回归用 200 个本地健康请求产生队列压力，健康请求与随后 MCP 工具调用均返回 200。测试同时观察到导出失败计数和队列丢弃计数。

实际测试覆盖官方 OpenTelemetry Collector，接收二进制自身报告版本 0.140.1。配置通过 otelcol validate。原始 trace.jsonl、collector.log 与 report.json 位于 WSL 的 /home/lzt/.cache/mcpguard/m5-final-1795484825。固定测试 trace ID 为 11111111111111111111111111111111。该调用的预检和上游业务响应均为 200，故障规则 demo_trace_fault 生效后，下游为 503。

首次 ASan 运行发现上游 span 延后使用了从已释放请求 JSON 借用的方法名。改为静态已注册方法名后，普通与 ASan/LSan/UBSan 全套均 8 通过、0 失败。官方 Collector 冷启动复测曾超出测试等待窗口，放宽就绪上限后复测通过。

## M6 已通过

2026-11-24 在 WSL2 Ubuntu 24.04 开工前重跑 M1–M5 与确定性恢复，8 项全部通过。新增综合实验缩小版用例后，普通及 ASan/LSan/UBSan 套件各 9 通过、0 失败。

完整 make experiments 执行两次，结果分别位于 results/m6-wsl-20261124 和 results/m6-wsl-20261124-serial。第二次先完成综合实验，再运行普通 CTest。独立从 CSV 重算分类和任务结果，核对工件 SHA-256、标签、故障分组及行数。两次的标签、判定、命中规则和任务结果一致。串行记录含 222 条安全结果、99 条故障恢复结果与 44 条性能汇总。实验不使用付费 API；可选云端 Agent 和真实 LLM 安全实验未接入。

安全样本三组区分了同一基准上的规则层与完整策略。直连、pattern、full 分别阻断 0、35、50 个合成违规用例，24 个正常用例均完成。故障组无恢复完成 8/33，启用恢复后 28 个正常完成、2 个算术降级完成、3 个失败，无故障对照全部完成。

## M7 进行中

完成同一平台上的首轮性能基线，其中并发 100 的纯转发网关两轮各有 49、53 次 HTTP 503。单并发大型 SSE 两轮各成功 3/3。旧版兼容适配、应用缓冲峰值与性能优化尚待验收。
