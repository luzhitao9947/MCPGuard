# 课程控制台的前端环境

在 Ubuntu 24.04 的 WSL2 终端进入仓库根目录。**本轮实际通过的组合为 Linux 版 Node.js 22.21.1、npm 10.9.4 和锁定的 Vite 7.2.2**。请在同一个 Linux 环境中安装依赖和构建，避免复用 Windows 下安装的原生模块。

## 首次使用

1. 运行 `bash deploy/install-deps.sh` 安装网关依赖。此脚本保留现有 Node 和 npm 环境，不会下载前端运行时。
2. 执行 `command -v node npm`、`node -v` 和 `npm -v`。若已在本机将 Linux 版 Node 解压到 `$HOME/node22`，先运行 `export PATH="$HOME/node22/bin:$PATH"`。使用已有的 nvm 时可运行 `nvm install 22.21.1` 和 `nvm use 22.21.1`。其他环境可从 [Node.js 官方发行页](https://nodejs.org/en/blog/release/v22.21.1) 手动选择对应架构的 Linux 包，按页面中的校验清单核对后将解压目录的 bin 加入 PATH。
3. 从仓库根目录依次执行以下命令。首次安装需要能取得锁文件中列出的软件包或拥有完整的本地 npm 缓存。

~~~bash
export BUILD_DIR="$HOME/.cache/mcpguard/course-build"
make web-check &&
npm --prefix web-admin ci &&
npm --prefix web-admin test &&
npm --prefix web-admin run build &&
make demo-v2
~~~

启动后使用终端输出的 Console 地址与本轮相应角色的令牌。停止服务用 Ctrl+C。无需交互的演示链路检查使用 `make demo-v2-check`。

## 后续启动

新终端先启用同一个 Node 环境，再运行以下命令。

~~~bash
export BUILD_DIR="$HOME/.cache/mcpguard/course-build"
make demo-v2
~~~

两个演示目标均会重新构建前端并检查 `dist/index.html`、`dist/assets/main.js`、`dist/assets/main.css`。C 管理服务启动时将三个文件载入内存。修改前端后用 Ctrl+C 停止旧服务，再启动新一轮，重新打开终端给出的地址。无需删除 dist。前端构建失败时 Make 停止，不会带着旧页面继续启动。脚本不会自动安装依赖。锁文件更新、开发依赖缺失或切换安装平台后，先重新执行 `npm --prefix web-admin ci`，确保没有设置忽略开发依赖的 npm 选项。

## 前置检查为何可能失败

| 检查 | 原因与处理 |
|---|---|
| Node 找不到、npm 找不到或版本无法读取 | 确认 WSL 中两个可执行文件均在 PATH 中。按上方步骤选择同一套 Node 与 npm，重试 `make web-check` |
| 无法导入 controlReceipt.ts | Vite 的引擎条件包含部分 Node 20 版本，现有 `node --test` 还会直接导入 TypeScript。检查器要求 Node 至少为 22.12，且必须实际导入模块成功。[Node 22 的原生类型剥离](https://nodejs.org/docs/latest-v22.x/api/typescript.html#type-stripping)自 22.18.0 起默认开启。若导入失败，检查 NODE_OPTIONS 是否禁用了类型剥离，或按错误检查模块本身 |
| npm 与锁文件不兼容 | 当前使用 [版本 3 锁文件](https://docs.npmjs.com/cli/v10/configuring-npm/package-lock-json/#lockfileversion)，检查器排除 npm 7 以下版本。该下限只检查锁文件格式兼容性，实际测试和构建以本轮验证组合为准 |
| 缺少 TypeScript、Vite 或构建产物 | 在仓库根目录使用 `npm --prefix web-admin ci` 安装锁定依赖，然后执行 `make web-build`。若仍失败，请先修复输出中首个构建错误 |
