# MCPGuard 2.4 · WSL2 交付物

此包面向 Ubuntu 24.04 x86-64。先在解压目录中运行 `sha256sum -c SHA256SUMS`。核对下载来源给出的外层摘要，再信任解压内容。程序使用系统动态库，两个 SPDX 清单和对应的包版本、库文件摘要、版权说明在 `qualification/Release-sbom` 和 `qualification/installed-sbom` 下。清单覆盖该 WSL 机器上的网关链接库和构建依赖。前端 npm 依赖由源码包的 package-lock.json 单独记录。SDK 测试环境、模型与依赖安装包没有打入本包。

| 文件 | 使用范围 |
|---|---|
| `Release/mcpguard` | 与短窗及中途停止的混合流量试验逐字节比对的构建树入口 |
| `Debug/mcpguard` | 启用 ASan 和 UBSan 的调试入口 |
| `installed/bin/mcpguard` | 独立安装入口，内嵌安装时确定的实验脚本绝对路径 |
| `installed/share/mcpguard/lab` | 实验服务所需的受控脚本、夹具及配置 |
| `web-admin/dist` | 实际构建和服务测试使用的前端静态资源 |
| `qualification` | 构建命令、标志、两套测试、互操作、安装与依赖清单 |

## 在另一台机器上安装

三个 ELF 文件用于保存当时的受测身份。内嵌辅助脚本绝对路径随构建位置而变。迁移机器时，请在 WSL 的 Linux 文件系统中解压源码包，并从源码根目录构建目标安装前缀。需要先按 README 安装开发依赖。不要让新版本直接接管唯一一份旧的 SQLite 数据库。停机并备份后，用独立副本验证迁移。遥测库升级至版本 4，旧版不能打开升级后的库。

~~~sh
set -eu
work=$(mktemp -d)
cmake -S . -B "$work/build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$work/installed"
cmake --build "$work/build" -j2
cmake --install "$work/build"
python3 -B tests/integration/s11_installed_workflow.py "$work/installed/bin/mcpguard"
~~~

上述命令在独立目录检验安装和本机工作流。不同安装前缀可能改变 ELF 摘要。若要单独检查管理页，使用 `python3 -B tests/integration/u8_web.py "$work/installed/bin/mcpguard" "$assets"`，其中 `assets` 为本包解压后的 web-admin/dist 的绝对路径。示例令牌、故障注入和回环夹具均仅供本机测试。
