# L2 branch-refresh 旧构建观测

在 WSL Ubuntu-24.04 中执行，临时目录为 `/dev/shm/l2-freshness-5BpozU`。构建、脚本和报告的 SHA-256 见 `manifest.json`。

```bash
set -e
cd /mnt/e/Ecode/MCPGuard
repo=$PWD
source_dir=/dev/shm/l1-join-jBuLsX
out=$(mktemp -d /dev/shm/l2-freshness-XXXXXX)
cp tests/integration/l2_catalog_freshness.py "$out/runner.py"
export TMPDIR=$out PYTHONPATH=$source_dir/tests/integration PYTHONDONTWRITEBYTECODE=1
cd "$out"
nice -n 19 ionice -c3 python3 runner.py "$source_dir/Release/mcpguard" --output "$out/observed" --baseline > "$out/check.log" 2>&1
```

快分支完成后放行慢分支前，单调时钟测得的等待时间见 `verified_wait_ns`。首个页面的 TTL 为 350 ms，第二页和慢分支均为 3000 ms。单页、双页的 25 ms 对照均为正值。等待超过 420 ms 后，缓存命中与冷读的四次返回均仍为正值。该命令的成功仅证明复现了过期传播。修复验证应去掉 `--baseline` 并使用新的输出目录。
