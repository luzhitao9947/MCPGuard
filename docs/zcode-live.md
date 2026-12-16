# 用 ZCode 连接 MCPGuard

## Windows 答辩电脑 · 双击启动

1. 双击桌面「MCPGuard-一键启动.bat」。等待独立控制台窗口显示「已连接」「只读」。已在运行的实例会被复用。直接访问 18788、刷新或主动退出后，页面仍需登录，重新双击即可。关闭控制台不会停止网关。
2. 在 Windows 本地 ZCode 中打开 `D:\ZCodeProject`，选择已登录的 GLM。若网关晚于 ZCode 启动，先在当前任务单独发送 `/reload`，再发起下文的综合诊断。登录过程不发送业务调用。
3. 桌面「MCPGuard-演示管理.bat」提供管理员入口（1）、切换变更定义（2）、恢复默认定义（3）、停止服务（4）。切换或停止需按 Y 确认。切换会重启网关并清空当前实时列表。ZCode 需重新发现工具。核对变更、批准和批准后重新调用仍由演示者操作。

启动器仅用于本机已配置的 Ubuntu-24.04、Windows Node.js 和 Chrome 或 Edge。它核对 WSL 服务进程、端口、Windows 转发和网页文件，用独立临时窗口完成已有登录流程。令牌仅由本地进程读取，不写入 BAT、网址或剪贴板。使用本机账户的人可以通过管理菜单打开管理员控制台，请保管好 Windows 会话。

Windows 端入口为 `tools\desktop\launch.bat`，带 `menu` 进入管理菜单。在重建开发环境时可执行 `npm.cmd ci --prefix tools/desktop --ignore-scripts` 安装锁定依赖。本机已安装。桌面入口依赖工程目录，移动工程后需同步修改入口路径。下方手动步骤供维护或其他机器使用。

## 2026 年 12 月 15 日桌面端复核

本机在 Windows ZCode 4.2.0.11320 的本地工作区 `D:\ZCodeProject` 已有单独的项目级 MCP 配置。此前 CLI 专用工作区保持原样。其他机器应根据自己的实际项目选择工作区。两种环境都不要把带 Authorization 的配置提交到 Git。

启动顺序很重要。本次 ZCode 先启动，第一次提示发现阶段连接失败。确认网关已在 18787 监听后，在同一任务中输入 `/reload`，成功发现两个工具。使用 GLM-5.4 个人套餐分别完成综合诊断和独立端口复查，关闭网页也能完成第二问。[实测记录](../results/landscape-20261215/README.md)列出重载、调用及上游证据。只读用户可在实时调用中切换「工具调用」「工具目录」「关键事件」，选中某行会暂停跟随；要追踪新请求请恢复跟随。

实时模式下的指纹读取 HTTP 202 表示仍在准备，只有 200 的有效列表才可确认没有待审项。若提示缺少匹配定义，请点击「重新获取证据」，并确认后端实际提供对应的定义与摘要。没有足够证据时不可批准。首次登记核对完整当前定义，已有批准项发生变化时要对照两版。

业务链路由 ZCode 直接访问 C 网关的 HTTP 数据端。网页只读网关保留的终态，只有管理员明确点击审批时才提交写操作。正常诊断没有实验任务、预置工具顺序或网页依赖。

## 本机操作

### 1. 启动网关

在 Ubuntu 24.04 WSL2 普通用户终端的仓库根目录执行。首次部署用[环境说明](course-environment.md)准备 Linux Node 和 npm，并用 `bash deploy/install-deps.sh` 安装编译依赖。

~~~bash
cd /mnt/e/Ecode/MCPGuard-GitHub
export PATH="$HOME/node22/bin:$PATH"
export BUILD_DIR="$HOME/.cache/mcpguard/zcode-20261214-build"
make live
~~~

本机两个初始工具已在私有状态目录登记。**全新的安装**先执行 `make web-check` 和 `npm --prefix web-admin ci`，人工核对 [tools/live.py](../tools/live.py) 的第一版工具定义后，首次将最后一行改为 `make live LIVE_ARGS='--enroll'`。这一步仅做工具目录登记，不发送工具调用。已有指纹库会拒绝重复登记。停止用 Ctrl+C。重启复用令牌与批准状态，重新产生实例 ID 和控制代际。[服务生命周期与隔离范围](live-serve.md)

| 用途 | 本机地址 | 凭据 |
|---|---|---|
| ZCode HTTP 数据面 | `http://127.0.0.1:18787/mcp` | WSL 私有目录中的 data.token |
| 浏览器监控 | `http://127.0.0.1:18788/` | reader.token 只读或 admin.token 管理 |
| 两个本地上游 | 网关私有路由 | 独立 HTTPS 和上游授权，不能用数据面令牌直连 |

令牌在 WSL 的 `~/.local/state/mcpguard-live/`。要打开只读网页，可在另一个 WSL 终端将只读凭据复制到 Windows 剪贴板，再粘贴到密码框。投影时隐藏终端，使用后清空剪贴板。管理员审批时自行将 reader 改为 admin。

~~~bash
tr -d '\n' < "$HOME/.local/state/mcpguard-live/reader.token" | clip.exe
~~~

### 2. ZCode 本机配置

本轮使用 Windows 上 ZCode 4.2.0.11320 附带的 CLI 0.18.4。配置作用域限定为单独的本机工作区，目录为 `%USERPROFILE%\ZCodeProject\MCPGuard-Live`。在 Windows PowerShell 工程根目录执行以下命令。脚本使用本机的 Node、Python 3.12、WSL 发行版 Ubuntu-24.04 和 `D:\ZCode`。其他位置使用 `--install` 和 `--distro`。

~~~powershell
Set-Location E:\Ecode\MCPGuard-GitHub
py -3.12 -B tools/zcode_live.py setup
py -3.12 -B tools/zcode_live.py status
~~~

`setup` 只向工程之外的专用工作区写入 `.zcode/config.json`，从 WSL 私有文件取得实际数据令牌。仓库[模板](../configs/zcode-mcpguard.example.json)的占位符不具备连接能力。检测到同名用户级声明时先停下，避免另一作用域覆盖。已有工作区的其他配置保留。只有在数据令牌已更换且确认替换同名条目时才使用 `setup --update`。默认数据端口固定为 18787，改端口时也要对应修改工作区声明、核对真实地址并重新信任。

当前连接用 `type=http` 和显式 `protocolVersion=2026-07-28`。实际协商通过 server/discover 和 tools/list，无需改用会话式旧入口。ZCode 工作区信任按声明摘要核对。本机通过官方 CLI 的 app-server 命令执行 mcp/list 和 workspace/mcp/trust，只批准该工作区的本机 HTTP 声明。工具请求仍然走 HTTP。新的工作区核对该声明后可执行下列命令，或按 GUI 中的信任提示操作。

~~~powershell
py -3.12 -B tools/zcode_live.py trust
py -3.12 -B tools/zcode_live.py status
~~~

`status` 会请求目录，不能据此证明模型已调用工具。检查返回值中的 trusted、connected、modern 和 toolCount。首次新建专用工作区只为本机两个实际工具配置精确执行权限，原用户配置和其他工作区不变。ZCode 内显示的名称可能带 mcp__mcpguard__ 前缀。批准使用工具与 MCPGuard 的定义审批各自独立。

### 3. GUI 答辩顺序

1. 在 **Windows 本机** ZCode 桌面端打开上述 MCPGuard-Live 文件夹。不要进入 SSH 或其他远程工作区。若以后改用远程工作区，应在实际运行 MCP 客户端的设备重新验证地址，远程的 127.0.0.1 指向远端自身。
2. 打开设置中的 MCP 服务器，选中该工作区，确认 mcpguard 的类型是 HTTP、地址是数据端、已启用且已信任。若桌面使用不同的工作区身份，按该版本显示的声明重新信任。不要重复创建用户级同名服务。新建任务或在现有任务发送 `/reload`，核对工具列表。
3. 选择已登录的智谱个人 Coding Plan 下的 GLM，确认没选到同名的 API Key 提供方。按正常提示确认两个工具的执行权限。打开管理网页，粘贴只读令牌登录「实时调用」。
4. 在 **ZCode** 提出下方任务 A。展开网页中的指标与 TCP 两行，核对采样值、请求号、耗时、Trace 和上游跨度。再关掉网页，提出任务 B，重新打开并登录同一个管理实例，查看新增记录。

> 请使用 MCPGuard 提供的工具，检查当前网关的运行指标，以及已登记节点 gateway 的服务端口是否可达，并说明你的判断依据。只使用这个 MCP 服务，报告本次实测值。

> 再检查一次已登记节点 gateway 的服务端口是否可达，只报告本次检查结果和实际耗时。

TCP 可达只能说明当次成功建立连接。网关不根据工具名认定请求来自某个客户端。演示时应把同一会话的工具记录和实际时间、结果及上游 Trace 一起核对。

### 4. 变更、批准与重新调用

要演示定义变化，停止当前服务，在同一 WSL 终端执行 `make live LIVE_ARGS='--revision 2'`，重新登录网页并让 ZCode 获取目录或发起新请求。对照 diagnostics__probe 的描述和 node.maxLength。完整安全模式会隐藏尚未批准的工具。若发现目录已经隐藏它，不应要求 ZCode 强制调用或表演固定 403。

管理员核对真实的已批准和待审批摘要及两份定义，点击「批准待审指纹」。HTTP 202 只表示受理。等界面确认同一控制代际和完成票号已应用，再在 ZCode 重新加载目录并提出新任务。旧请求不会自动继续。演示后恢复第一版也需要按新观察到的摘要复核批准。

## CLI 调试

本机使用单独的 CLI 个人套餐配置和凭据目录，不读取或复制桌面登录凭据。首次登录或官方授权失效时，执行 `py -3.12 -B tools/zcode_live.py login`，由本人按官方输出完成授权。本机已经完成此次登录。命令行不会自动选择其他模型提供方。不要把授权 URL、凭据目录或工作区实际配置放进仓库。

~~~powershell
py -3.12 -X utf8 -B tools/zcode_live.py ask --prompt '请使用 MCPGuard 提供的工具检查当前网关的运行指标，以及已登记节点 gateway 的服务端口是否可达。只使用 MCPGuard 工具，报告观测依据。'
~~~

上面的 ask 默认使用 build。此版本在非交互 build 下没有逐次审批客户端，即使进程返回 0，也可能只得到一份权限不足的说明。**本次成功的非交互测试**使用下方显式 `--guarded`。只在已经核对声明、只接入这两个本地工具的专用工作区使用它。此模式会自动放行普通工具，不能拿来执行不受信的任务。脚本检查工作区声明、限制常见终端、文件、浏览器等工具，并把自然语言交给 ZCode。未改全局权限，GUI 演示仍可逐次确认。详见 [ZCode 权限模式](https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/docs/usage/05-permissions.md)。

~~~powershell
py -3.12 -X utf8 -B tools/zcode_live.py ask --guarded --prompt '请使用 MCPGuard 提供的工具检查当前网关的运行指标，以及已登记节点 gateway 的服务端口是否可达。只使用 MCPGuard 工具，报告观测依据。'
~~~

将上条命令返回的 sessionId 作为 `--resume` 参数传给下一条 ask 即可延续同一 CLI 会话。12 月 14 日的 [CLI 验收报告](../results/zcode-20261214/README.md)仅覆盖命令行客户端。桌面 GUI 的模型与认证由 ZCode 本身管理，次日的桌面实测另列于本页开头。

[官方 MCP 设置与作用域](https://zcode.z.ai/cn/docs/mcp-services) · [ZCode CLI MCP 使用说明](https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/docs/usage/07-mcp.md) · [配置字段](https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/packages/adapters/src/config/schema.ts) · [模型与运行配置分离](https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/docs/usage/03-config.md)
