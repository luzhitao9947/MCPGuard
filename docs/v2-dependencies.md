# MCPGuard 2.0 依赖及许可材料

WSL2 Ubuntu 24.04 的 C Release 验收记录了 libevent 2.1.12-stable、libcurl 8.5.0、json-c 0.17、PCRE2 10.42、ICU 74.2、SQLite 3.45.1 和 OpenSSL 3.0.13。源码包由 Ubuntu 构建环境编译并动态使用系统库。各包具体版权及许可条款以本机 `/usr/share/doc/libevent-dev`、`/usr/share/doc/libcurl4-openssl-dev`、`/usr/share/doc/libjson-c-dev`、`/usr/share/doc/libpcre2-dev`、`/usr/share/doc/libicu-dev`、`/usr/share/doc/libsqlite3-dev` 和 `/usr/share/doc/libssl-dev` 的 `copyright` 为准。C 依赖安装入口见 [安装清单](../deploy/install-deps.sh)。

随压缩包分发的 Web 构建附带其运行依赖的许可及声明文件。清单包含 React、ReactDOM、scheduler、loose-envify、js-tokens、ECharts、zrender 和 tslib 的实际版本及原文件 SHA-256。Vite 与 TypeScript 用于构建，版本和直接开发依赖可从锁文件核对。[前端许可清单](licenses/web-admin/manifest.json) · [前端锁文件](../web-admin/package-lock.json)

本地实模验收使用现有的 node-llama-cpp 3.22.3 和 Qwen GGUF。引擎及模型权重未随源码包分发。模型身份和权重摘要见 [实模记录](../results/v2-local-model-workflow-20261203/manifest.json)。
