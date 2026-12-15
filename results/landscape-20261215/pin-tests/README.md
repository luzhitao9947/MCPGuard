# 实时指纹审批的浏览器定向验证

2026-12-15，Windows Node.js 26.1.0 通过已有 playwright-core 1.63.0-alpha-2026-08-31 驱动无头 Chrome 158.0.8127.108，视口 1366×768。WSL2 Ubuntu 24.04 普通用户使用独立临时目录，四个固定端口为 18987–18990。全程没有 ZCode 会话或模型调用。

[第二轮记录](trial-2/checks.json)和[退出状态](trial-2.exit)对应 CSS 摘要 49ba7cd0…、JS 6ecf2bce…，包含以下两类验证。首轮同样通过了功能检查，图形样式调整后再次独立执行。首轮截图记录旧样式。

## 真实回环服务

[浏览器脚本](../../../tests/browser/pin-review.cjs)使用 tools.live 启动原 C 网关和 HTTPS 工具，不带 --enroll。脚本客户端发起真实 tools/list。浏览器通过管理接口执行审批，POST 202 后等待对应控制票号已应用，再发起新的目录查询。

- 第一版目录最初为空。管理员在「实时调用」中核对[首次登记的完整定义](trial-2/initial-definition.png)，两个真实批准票号分别为 1 和 2。重新查询可见两个工具。
- 同一临时目录重启第二版。diagnostics__probe 因定义变化从目录隐藏，客户端仍可见 metrics__sample。[只读账户](trial-2/reader-before.png)在两处均无审批按钮，直接提交同一待审摘要得到 HTTP 403。
- 在全新管理员浏览器上下文中查看[待审状态](trial-2/before.png)与[定义差异](trial-2/compare.png)，核对 node.maxLength 从 48 改为 16。在「工具指纹」中提交变更，[票号 3 确认应用](trial-2/after.png)，新目录恢复两个工具。原有目录请求并未自动重放。
- 进程退出后核对 18987–18990 均无监听。验证回执不保存访问令牌。

## 仅浏览器拦截的异常路径

分别注入 GET /pins 的 202 和空数组、200 和空数组、503；另外模拟定义快照缺失与摘要不匹配。验证加载与失败状态不会显示为已确认空列表，证据不完整时两处禁止批准，重新获取有效数据后才允许操作。模拟跨越 202 返回的旧轮询，旧轮询恰好带有同号成功状态，页面仍需等待新轮询。新轮询返回拒绝时显示拒绝，另一个控制代际的收据也无法确认。两笔模拟审批由浏览器拦截，不进入 SQLite。预期的 503 网络错误一次，页面错误和其他控制台错误均为零。

## 命令

在仓库根目录、已有 dist 构建且端口空闲时，设置 NODE_PATH 为 playwright-core 所在的外部 node_modules，CHROME 为已安装浏览器路径。下列路径对应本轮 WSL 用户目录，输出目录应为新的同级目录。

~~~powershell
node tests/browser/pin-review.cjs results/landscape-20261215/pin-tests/recheck /home/lzt/.cache/mcpguard/zcode-20261214-build/mcpguard
~~~

第二轮测试脚本 SHA-256 为 7c619f8390c2b25ce0bee9e07b45f02057dc83a71674a8049fdc2e3b4863d2d1。网关、界面资产、代际与票号见 checks.json。
