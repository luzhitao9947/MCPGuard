# 青绿山水控制台与 ZCode 桌面实测

2026 年 12 月 15 日，分支 course/landscape-20261215。开始时本地工作树干净，GitHub main 与标签 zcode-live-20261214 均解析为 23e4d32b9d5e08747b4f2bc4afe905cfd0798805。本次界面及测试代码提交 e2be76373c8a034318df9f641da79562ef23b2fe。C 网关与协议沿用该基线，受测 WSL2 Debug 程序 SHA-256 为 `f8fa15661a431a5019bf3c3e2c2f0d5bdb200889d93ca4317dfedd2b2cc27dca`。

## 本机桌面端

客户端为 Windows ZCode 4.2.0.11320，内置客户端 0.18.4。通过本人已配置的本地工作区和 BigModel 个人 Coding Plan，使用 GLM-5.4。客户端到网关为 HTTP 127.0.0.1:18787/mcp，协议 2026-07-28。管理页为 18788，只读监控无写请求。两个 HTTPS 上游实际执行测量。没有用 CLI、SDK 或六阶段脚本代替以下两问。

| 时点（北京时间） | 现象 | 证据 |
|---|---|---|
| 11:10 | 初问时客户端报告发现连接失败，没有发生业务调用。网关启动前已经打开客户端 | [初次失败及后续成功同屏](gui-A.jpeg) |
| 11:11:57 | 在该任务执行 /reload 后恢复。server/discover、tools/list 均为 HTTP 200，目录 2 项 | [客户端事件](desktop-events.json) |
| 11:13:45 | 综合诊断。由客户端进行一次 ToolSearch，随后调用指标采样和端口探测。活动 1、排队 0、上游 1，定时器峰值 68,956 μs。TCP connected，403 μs | [网页实测](desktop-A/all.png) · [指标](desktop-A/metrics__sample.png) · [端口](desktop-A/diagnostics__probe.png) |
| 11:16:28 | 已关闭监控浏览器，追问只测端口。唯一新增请求返回 200，connected，432 μs，重开时已保留第 5 条记录 | [桌面两问原图](gui-B.jpeg) · [重开网页](desktop-B/all.png) |

403 μs 是工具建连用时，HTTP 状态为 200。三个上游原始采样时间分别为 1797304425817、1797304425839、1797304588628 ms。客户端工具记录、网关业务转发、对端接收与实际执行按客户端轮次、工具名称、观测值、网关 Trace 与跨度父子关系核对。ZCode 任务 traceId 与 MCP 网络 trace_id 不共用命名空间。第一问两笔网关处理用时 14.356 和 7.975 ms，第二问用时 10.899 ms。以上是单次样本，不能推断外部服务持续健康。

数据来自 run-zdkuf409，控制代际 11249202a39a01d79e953754acfcb545。[gateway.json](gateway.json)和[upstream.json](upstream.json)只保留对应五条记录的事件，客户端仅保留本次会话的必要事件字段。两张实际桌面截图在收起其他历史任务后取得，未包含登录令牌。可在源码根目录离线执行 `python3 -B results/landscape-20261215/verify.py`，与[输出](verification.json)对照。截图中的文本另行人工比对。脚本不发起模型请求。

## 网页与回归

- 正式界面采用内联 SVG。没有增加新的资源路径或 CDN。只展示 /calls 当前进程记录。分类切换、暂停、查看详情和恢复跟随均使用真实记录。[浏览器 A](desktop-A/browser.json)和[浏览器 B](desktop-B/browser.json)均无控制台错误及管理写请求。实测 1366×768、1920×1080、920×860、420×820。[投影](desktop-A/all.png) · [窄屏](desktop-A/phone.png) · [分屏](desktop-A/split.png)
- 第一版截图发现通用图标选择器将山水缩为 20 px，已限定作用域。第二版通过实际服务完成两问。大屏复查时发现时间戳末位折行，交付版只扩大时间及耗时列。脚本的 styles 模式仅替换浏览器读取的 CSS，仍连接同一真实网关，断言时间与耗时不折行。[大屏改后](layout-final/full-hd.png) · [浏览器记录](layout-final/browser.json)。最后再次构建并实际验证 C 服务的三份资源。[构建日志](build-final/stdout.log)含程序及资源摘要。JS 约 715 kB，保留单包大小提示。
- WSL2 Ubuntu 24.04、Node 22.21.1、npm 10.9.4，`npm --prefix web-admin test` 30/30 通过，`make web-build` 构建通过。`python3 -B tests/integration/u8_web.py "$BUILD_DIR/mcpguard" web-admin/dist` 通过。原[六阶段演示](course-regression.log)另用两个隔离进程做按钮回归，两轮通过。
- [审批专项](pin-tests/README.md)在独立临时服务逐项核查真实首次登记、定义变化、3 张回执、只读直发 403；另有八项浏览器拦截测试，区分 202、空、不可用、缺证、错配及旧回执。未将异常模拟算成 ZCode 真实业务。[原始差异对照](pin-tests/trial-2/compare.png)
- [旧版四轮](baseline/README.md)只做离线复核，按冻结提交核对源码与工具执行。未改写旧实验数据。未重启历史长窗。

用独立目录复测时，在 Windows 指定实际安装的 CHROME 与含 playwright-core 的 NODE_PATH。使用 `node tests/browser/landscape.cjs <新目录> watch 2` 启动只读监控，待 ready.json 后由桌面端请求。浏览器退出后提出追问，再执行 `node tests/browser/landscape.cjs <另一新目录> read`。本机已安装的 Chrome 158 用于实际浏览器验收。首次连接失败可按[桌面接入说明](../../docs/zcode-live.md)检查网关监听并重载。场景展示时不共享账户凭据或令牌文件。
