# MCPGuard 2.4 本地交付

在 WSL2 Ubuntu 24.04 上解压组合包后，先在同一目录运行 `sha256sum -c SHA256SUMS`，对照另行提供的外层摘要。三个子包各有自己的 SHA256SUMS。原始实验文件仅供本地授权复核，不随 Git 公开。历史交接版本的外部大数据仍独立留存。

| 文件 | 首先阅读 | 主要用途 |
|---|---|---|
| MCPGuard-2.4-source.zip | START_HERE.md | 代码、协议、研究报告、门禁收据和精选数据 |
| MCPGuard-2.4-WSL2.zip | INSTALL.md | 实测 Release、Sanitizer、安装目录、Web、SBOM 和原始门禁日志 |
| MCPGuard-2.4-raw.zip | 源码中的 docs/r10-data-index.md | R3、R4 完整原始对照，R9 主动停止前的网络与遥测日志 |
| RELEASE.json | 构建和归档标识 | 逐包摘要、文件数、版本和已知限制 |

在空目录分别解压，避免把同名实验文件覆盖到现有工程。组合包内层 ZIP 使用固定日期以便重建。实测时钟、退出状态和收据见原始记录。

~~~sh
set -eu
unzip -q MCPGuard-2.4-source.zip -d source
unzip -q MCPGuard-2.4-WSL2.zip -d binaries
unzip -q MCPGuard-2.4-raw.zip -d raw
for part in source binaries raw; do (cd "$part" && sha256sum -c --quiet SHA256SUMS); done
cd source
python3 -B -m tools.r10_replay --raw ../raw
python3 -B -m tools.r10_check ../binaries/qualification ../binaries/web-admin
~~~

仅有源码包时可运行 `python3 -B -m tools.r10_replay`。它核对逐表结果与短窗收据。有原始包时加 `--raw`，程序会进一步逐请求核对派发、回执、故障恢复和客户端取消。两条路径均不重新投放流量、不调用模型。用户已取消耐久测试，四小时窗口仅核验停止前最后一个完整检查点内的 3,120 个请求。没有四小时终态。

## 在后续课程演示分支复核历史门禁

R10 的 `replay-recheck/test.sha256` 指向提交 `cb63c3ef919958a5c23c7a41351daf8365346221` 保存的 L3 脚本。本分支改进了等待条件。当前版 `tools.r10_check` 在 Git 工作区按该提交读取原始文件，并按冻结清单验摘要。若浅克隆缺少该对象，或在 Git 之外运行，可显式指定上面解压出的 2.4 源码根目录。在当前分支仓库根目录执行以下命令，`bundle` 为三个子包分别解压后的父目录。

~~~sh
python3 -B -m tools.r10_check "$bundle/binaries/qualification" "$bundle/binaries/web-admin" \
    --source-root "$bundle/source"
~~~

显式传入其他版本脚本时，校验会拒绝摘要不匹配的输入。课程演示分支的新增验证与历史门禁分列在[本次记录](../results/course-20261214/l3/README.md)中。
