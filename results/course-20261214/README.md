# 课程演示验收 · 2026-12-14

**两轮实际 Chrome 操作均通过。** 课程代码版本 `f9a21e6c1004f01d81e20439ac1e55a162129fe0`，分支 `course/console-demo-20261214`。开始时工作树干净，本地与远端 main 均为 `cb63c3ef919958a5c23c7a41351daf8365346221`。本轮在该提交上修改，测试通过后分三次提交代码，文档、证据和活动清单随后单独归档。此前的 2.4 研究发布记录不计入本轮测试。

[启动与答辩](../../docs/course-demo.md) · [网络函数与多线程](../../docs/course-network.md) · [改动输入摘要](sources.sha256)

## 浏览器与网关对照

Windows 上用 Node 26.1.0、已有 playwright-core 1.63.0-alpha-2026-08-31 驱动 Chrome 158.0.8127.108。每轮由测试脚本独立启动 Ubuntu 24.04 WSL2 中的实际 demo 启动器、C 网关和本地工具服务。浏览器连接启动器实际打印的本机地址，凭据仅在内存中传递。该测试调用与 make 相同的 demo 函数，通过测试专用 stdin 结束等待来清理，未模拟 HTTP 应答。脚本用管理员按钮进行明确审批，先断言看过差异时尚未提交审批，再点击按钮。两个会话均从 normal 配置及未急停状态开始。

| 轮次 | 目录名 | 控制代际 | 工作流 | 五次固定探测 | 只读直发写请求 |
|---|---|---|---|---|---|
| [第一轮](browser-final/round-1.json) | run-fwafvws3 | 799c938828d21baf876d03ba3ee77ed1 | 三项 200，25 个跨度，TCP 506 μs | 200 → 403 → 200 → 503 → 200 | 403 |
| [第二轮](browser-final/round-2.json) | run-2mmyklec | 2b2da6eaf98e9649d2d1463b5cf1f6c2 | 三项 200，25 个跨度，TCP 85 μs | 200 → 403 → 200 → 503 → 200 | 403 |

每轮任务号依次为 1、2、3、5、7、9，控制票号 4、6、8 对应审批、发布、急停。六个任务使用独立 Trace。控制台先核对网关受理后的同代际完成状态，再读取任务终态和业务应答。五次固定探测的 403 有 definition_quarantined 和安全检查 DENY，503 有 course-fault 的 pre_request 应用跨度，正常和恢复请求返回 stable 或 schema，审批前待审值与审批后批准值一致。日志数据来自受控夹具，指标采样和 TCP 连接实际发生。

[停机后对账](sessions/linked.json)记录两轮各九行 SQLite 控制审计及各任务图。数据库提交记录只作补充。原始运行目录由 WSL 用户在 `$HOME/.cache/mcpguard/demo` 下保管。两次均正常退出，session.json 已移除，故障停止开关持久化为 1。已用 [check_sessions.py](check_sessions.py) 只读核对已保存任务、主网关图、子网关图、浏览器数据与磁盘资源摘要。复查该脚本需要原机运行目录和对应 dist。交付包保留独立的结果与图，无需原目录即可查阅。

**页面检查。** [首屏](browser-final/start.png)、[拦截](browser-final/quarantine.png)、[人工审批](browser-final/approval.png)、[故障](browser-final/fault.png)、[恢复](browser-final/restored.png)、[只读](browser-final/reader.png)和[断线](browser-final/disconnected.png)为 1366×768。[调用链](browser-final/trace.png)为 1920×1080，[窄屏](browser-final/narrow.png)为 420×820。两轮均检查视口无页面级横向溢出。Chrome 禁网是一次主动的故障模拟，分别产生 5 条 ERR_INTERNET_DISCONNECTED，重新联网后界面恢复。联网时控制台错误和未捕获异常为零。HTML、JS 和 CSS 都从实际网关返回 200，响应摘要与最终 dist 一致。测试没有在登录框含令牌时截图。

## 执行与结果

| 范围 | 结果及证据 |
|---|---|
| L3 | [原谓词反例及 3 个定向单测](l3/README.md)通过。用本轮新脚本驱动两份已核实身份的历史二进制，真实重放 3 组 12 个跨度，其中 11 个确认，最终 32 个唯一跨度。旧脚本按原 Git blob 和显式历史源码验证，错版拒绝。该项只变更测试，其他网关改动由本轮 C 构建验收 |
| 环境 | [安装与异常检查](environment/README.md)含真实 npm ci、版本不适配、缺依赖、旧页面更新和构建失败停止。锁文件摘要未变 |
| C 控制面 | [CTest 输出](check2/stdout.log)为 u3.admin、u8.roles_audit、u8.web、u8.approval、u8.experiments 5/5。普通配置不列出 course，直接提交被拒。额外检查只读写入、Host 和 Origin |
| 任务异常 | [真实控制进程与回收](job-test2/stdout.log)。缺私有会话时 FAILED，主动取消得到 CANCELLED，暂停专用测试组后得到 TIMED_OUT。三种状态均核查进程组清理，后两者运行中和结束后的数据面探测均为 200。调整测试目录后重跑 u8.experiments 通过 |
| 最终构建 | [实际命令](verified/run.sh)与[输出](verified/stdout.log)。WSL Node 22.21.1、npm 10.9.4，19/19 单测通过。前端构建和 make demo-v2-check 通过，实际资源再经 u8_web.py 检查。Vite 提示单文件超过 500 kB，保留与 C 预载规则匹配的单 JS，大小约 691 kB，低于 2 MiB 上限 |
| 页面 | [测试程序](../../tests/browser/course.cjs)与[终端输出](browser-final.log)。两轮均登录、运行诊断、查看调用链、检查定义、审批、发布、恢复、打开概览和任务记录、只读回看、直接拒写、断网及重连。旧任务、投错阶段、假 403、假 503、缺字段和重试恢复另由单元测试合成输入验证 |

本机运行下列命令。构建目录位于 WSL ext4。脚本中的本机绝对路径仅标识本轮环境。新机器按[启动指南](../../docs/course-demo.md)准备路径。

~~~bash
export PATH="$HOME/node22/bin:$PATH"
export BUILD_DIR="$HOME/.cache/mcpguard/course-20261214-build"
make web-check
npm --prefix web-admin ci
npm --prefix web-admin test
npm --prefix web-admin run build
make demo-v2-check
ctest --test-dir "$BUILD_DIR" --output-on-failure --no-tests=error -R '^(u8\.web|u8\.experiments|u8\.approval|u8\.roles_audit|u3\.admin)$' -j1
python3 -B tests/integration/u8_web.py "$BUILD_DIR/mcpguard" web-admin/dist
python3 -B tests/integration/course_jobs.py "$BUILD_DIR/mcpguard"
python3 -B -m unittest discover -s tests/unit -p 'l3_spool_snapshot_test.py' -v
~~~

Windows 浏览器复核须在仓库根目录，用本机已有的独立 playwright-core 和 Chrome。将 NODE_PATH 指向含 playwright-core 的 node_modules，CHROME 指向浏览器可执行文件。无需把测试驱动添加到前端依赖。下例用本轮 WSL 用户路径和全新结果目录名。

~~~powershell
$env:CHROME = "C:\Program Files\Google\Chrome\Application\chrome.exe"
node tests/browser/course.cjs results/course-new-browser /home/lzt/.cache/mcpguard/course-20261214-build/mcpguard
~~~

## 失败、调整与限制

- [冷启动](probe1/stderr.log)首次未在 5 秒内返回端口，演示启动器单独将默认等待设为 30 秒。实际业务和任务超时未放宽。
- [首次浏览器连接](browser1.log)遇到 WSL 端口尚不可达，驱动仅对初次导航连接被拒做有界重试。第二次浏览器尝试走完一轮后因[控制台错误](browser2/round-1.json)未通过。调整后，未配置历史记录时不请求 /evidence，浏览器自动图标请求仅返回空的 204，原同源与管理权限约束仍在。第三次两轮通过后，又收紧缺字段验收与失败后只读回看逻辑，最终采用上表新两轮。
- [任务异常夹具首次失败](job-test/stderr.log)使用了与启动器不同的 runs 目录。仅将演示夹具改成 jobs，保留非演示配置。实际重测见上表。
- 新轮次需要重启。实验列表仅有有限容量，较早结果应从「运行实验」的历史入口或本地保留目录读取。浏览器刷新后显示已观测结果，不补造先前页面的控制确认。本轮没有运行真实模型、云服务、长期研究或全套历史回归。
