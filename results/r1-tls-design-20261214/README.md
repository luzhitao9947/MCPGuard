# R1 证书核验与连接生命周期

原始异常保持 `UNKNOWN_ROOT_CAUSE`。历史 Release 首次验收 114/115，[原始日志第 211–234 行](../l10-research-gate-20261213/Release-tests.log#L211-L234)记录了左路指纹获准后业务请求返回 502，随后右路预检也返回 502。两次都发生了证书核验错误。当时未记录具体证书、验证子码或故障时的墙钟。原单项复测通过和 Debug 首轮 115/115 均予保留。

**相同 curl 结果对应四种可控条件。** 两份历史构建分别按 [预声明](protocol.md) 执行。每种证书负对照在 Release 和 Debug 各出现一次，网关均返回 502，curl 均返回 60，上游收到的 HTTP 请求均为零。测试进程的 C 观察器将易混淆的失败分开。

| 本机受控条件 | Release 和 Debug 各自的 `CURLINFO_SSL_VERIFYRESULT` | 服务端观测 |
|---|---:|---|
| 信任链配置为另一 CA | 20 | 收到 unknown CA 告警 |
| 固定地址正确，证书名称不符 | 1 | 完成握手，未收到 HTTP |
| 已过期 | 10 | 收到过期告警 |
| 尚未生效 | 9 | 收到 bad certificate 告警 |

这些数字对应所测 WSL2、libcurl 8.5.0 和 OpenSSL 3.0.13。原日志缺少区分四种情况的字段，无法据此判定首次失败属于哪一类。

## 有效证书窗口

下表各行均为**每份构建**独立取得的次数。两份构建的计数相同。传输包括目录、预检和实际调用。每窗有一次旧认证值预期被拒，TLS 已成功，HTTPS 上游返回 401，网关返回 502。正常业务调用含每窗一次明文对照。证书负对照单列。

| 条件 | 窗口 | 核验异常 / HTTPS 传输 | 成功握手 | HTTP 连接复用 | 正常业务成功 | 旧认证拒绝 |
|---|---:|---:|---:|---:|---:|---:|
| 新证书，无观察器 | 3 | 0 / 57 | 57 | 0 | 27 / 27 | 3 |
| 新证书，加载观察器 | 3 | 0 / 57 | 57 | 0 | 27 / 27 | 3 |
| 网关启动后替换 CA 路径并移除叶证书文件 | 1 | 0 / 19 | 19 | 0 | 9 / 9 | 1 |
| 固定 IP 与证书域名 | 1 | 0 / 19 | 19 | 0 | 9 / 9 | 1 |
| 回环 DNS 解析与地址范围约束 | 1 | 0 / 19 | 19 | 0 | 9 / 9 | 1 |
| HTTP/1.1 只读连接池 | 1 | 0 / 19 | 4 | 15 | 9 / 9 | 1 |
| 合计 | 10 | 0 / 190 | 175 | 15 | 90 / 90 | 10 |

每轮使用不同 CA 和叶证书。两台 HTTPS 服务共享同一证书，端口和认证值独立。证书摘要、文件身份、有效期和双时钟采样均随窗口记录。20 窗握手时间均在证书有效期内。同窗实测墙钟与单调钟之差的最大极差在 Release 为 1,588 ns，在 Debug 为 19,638 ns。握手未观察到 TLS 会话恢复。

两台上游在预检回复前同步等待，20 次同步点均观察到 2 个在途上游请求和 2 个请求上下文。网关在凭据轮换前后分两次运行，40 次退出前均观察到这两项资源归零，之后才停止 HTTPS 服务并清理临时目录。加载观察器的正常窗口共核对 308 个 easy handle，包括明文对照。每个句柄都完成创建、加入、移除、清理，移除时 multi 与私有所有者匹配。HTTPS 连接两端口号与实际服务端请求逐组相符。

本次观测范围是两路可控并发及本机回环 TLS。上述传输共享证书和进程，不能据此推断独立故障概率。网关的证书链、主机名、可信端点及业务指纹检查保持开启，生产源码未修改。

## 证据和复现

[逐窗计划及结果摘要](summary.json)由 `python -B results/r1-tls-design-20261214/verify.py` 离线重算。脚本先核验 Release 和 Debug 各自的清单，再读取逐窗原始记录。每个子目录有独立的 `plan.json`、`run-*.json`、四个证书负对照、`report.json` 和 `manifest.json`。目录外的 `release-smoke*` 是加入服务端同步点之前的夹具试运行摘要、计划和摘要清单，未计入上述窗口。WSL 回收该轮临时目录后，原始试运行逐次记录已不可用。

实测使用 [L10 摘要](../l10-research-gate-20261213/binaries.sha256)对应的外部冻结二进制，核对结果见 [verified.log](verified.log)。`sources.sha256` 记录原始路径与运行身份，临时观察器须重新编译。WSL2 Ubuntu 24.04，Python 3.12.3，GCC 13.3.0。以下在仓库根目录执行，`frozen` 指向已解包且符合 L10 摘要的外部候选，输出到新的独立目录。

```bash
set -eu -o pipefail
reference="$PWD/results/l10-research-gate-20261213"
(cd "${frozen:?set the archive root}" && sha256sum -c "$reference/binaries.sha256")
export TMPDIR=/dev/shm PYTHONDONTWRITEBYTECODE=1
export ASAN_OPTIONS=detect_leaks=1:halt_on_error=1 UBSAN_OPTIONS=halt_on_error=1
scratch=$(mktemp -d /dev/shm/r1-tls-XXXXXX)
out=$(mktemp -d "$PWD/results/r1-replay-XXXXXX")
cc -std=c11 -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -shared -fPIC \
  tests/integration/r1_curl_observer.c -ldl -lcurl -o "$scratch/probe.so"
for variant in Release Debug; do
  nice -n 19 python3 tests/integration/r1_tls_lifecycle.py "$frozen/$variant/mcpguard" \
    "$out/$variant" --observer "$scratch/probe.so" --rounds 3 2>&1 | tee "$out/$variant.log"
done
cp results/r1-tls-design-20261214/verify.py "$out/"
python3 -B "$out/verify.py"
```
