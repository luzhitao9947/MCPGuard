# 前端环境与旧构建防误用

本目录只核对环境和构建行为。新界面的实际交互见同轮浏览器记录。当前工作目录为 WSL Ubuntu 24.04 中的仓库根目录，Linux 版 Node 来自现有 `$HOME/node22/bin`。没有升级依赖。

- [before.log](before.log) 在界面修改前于主工作目录执行 `npm --prefix web-admin ci`、`npm --prefix web-admin test`、`npm --prefix web-admin run build`。安装 26 个包，9 项通过，生成 3 份资源。前后锁文件 SHA-256 一致。安装进程关闭了 npm 的 audit 和 fund 输出。
- [preflight.log](preflight.log) 是接入构建前检查后的中间记录。后续将 npm 版本检测改用实际的 `npm --version`，最终检查以 [check.log](check.log) 为准。
- [check.sh](check.sh) 从 Git 的 cb63c3e 取旧界面，叠加本轮的 Makefile、package.json 和运行时检查，所有测试均在临时目录执行。使用 `bash results/course-20261214/environment/check.sh` 复核，退出码为 0。日志开头列出这几份文件的摘要。

检查先隔离 PATH 模拟缺少 node 或 npm，使用仅报告版本号的临时命令模拟 npm 6，再让真实 Node 关闭原生类型剥离，最后使用尚未安装依赖的目录。各条件均按预期失败并给出操作提示。随后按锁文件安装，原有测试和构建通过。修改入口标题并保留原 dist，重新构建的页面已带新标题。故意引入 TS2322 类型错误后，两个演示目标均在编译环节返回非零，均未触发 Python 启动器。Vite 报告 JavaScript 文件大于 500 kB，产物保留管理网关预加载的三个固定路径。
