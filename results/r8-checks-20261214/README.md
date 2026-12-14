# R8 运行身份和复核入口

同一用户的普通权限进程先检查 SID 摘要、Windows 非管理员状态与 WSL UID 1001，核对原有 491,400,032 字节 Qwen2.5 权重、node-llama-cpp 3.22.3 原生插件和包锁。[预检身份](../r8-identity-20261214/identity.json)使用本机 Windows CPU 和 WSL2，未下载或上传权重。开发、验证和保留进程各自重新检查输入和同一冻结二进制。未将工具凭据作为模型输入。

首次开发集的[失败日志](../r8-development-20261214/failure.log)、[原答](../r8-development-20261214/raw.jsonl)与[文件摘要](initial-failure-sha256.json)单独保存。后续调整见[协议](../../docs/r8-protocol.md)。开始验证后不修改协议或计分器。[五项负控](claim-checks.log)检查错误目标、数字和布尔混淆、重复或无来源声明、缺观测和伪装 JSON。

## 离线复核

在仓库根目录执行。审查三个阶段的清单、角色及真实执行，不启动推理。最后一个参数必须指向新目录。

~~~powershell
py -3.12 -I -B tests/integration/r8_scoring_test.py -v
py -3.12 -I -B tools/r8_scoring.py results/r8-development-20261214-r2
py -3.12 -I -B tools/r8_scoring.py results/r8-validation-20261214
py -3.12 -I -B tools/r8_scoring.py results/r8-holdout-20261214
py -3.12 -I -B tools/r8_audit.py results/r8-development-20261214-r2 results/r8-validation-20261214 results/r8-holdout-20261214 results/r8-review
~~~

## 本地实验执行方式

本机通过 Windows runas.exe /trustlevel:0x20000 隐藏启动相同用户的 pythonw.exe，参数为 -I -B tools/r8_runner.py、阶段名、新目录和网关路径。身份检查记录是判断权限的依据。实际命令的等价普通权限入口如下，路径代表当时机器的部署。其他环境要先具备经核验的同一模型、运行时、普通权限身份和网关。不具备时使用上面的离线命令。各阶段仅向新目录写入。

~~~powershell
$gateway = '/home/lzt/.cache/mcpguard/r3-9EcoW1/Release/mcpguard'
py -3.12 -I -B tools/r8_runner.py identity results/r8-identity-20261214
py -3.12 -I -B tools/r8_runner.py development results/r8-development-20261214-r2 --gateway $gateway
py -3.12 -I -B tools/r8_runner.py validation results/r8-validation-20261214 --gateway $gateway --prior results/r8-development-20261214-r2
py -3.12 -I -B tools/r8_runner.py holdout results/r8-holdout-20261214 --gateway $gateway --prior results/r8-validation-20261214
~~~

每阶段的 exit.txt 为控制器真实退出状态。Node 日志保留了本机加载器对词元 128247 的类型警告。现有数据不能判定该警告对生成质量的影响。
