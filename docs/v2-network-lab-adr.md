# ADR U5 隔离网络实验

实验入口使用 rootless unshare 创建私有用户、PID 和网络命名空间。Agent、网关及上游各处于独立网络命名空间，两条 veth 链路只存在于实验内部。实验中继将私有接口上的连接映射到原有回环监听，网关和上游使用真实 MCP HTTP。网络故障只配置在网关到上游方向的 mg-up 接口。

在 WSL 从项目根目录执行 python3 -B -m network_lab.run --gateway <WSL 网关可执行文件> --profile <模式>。支持 delay、jitter、loss、duplicate、reorder、rate 和 link-down。每次运行都记录基准、故障、恢复三个真实请求的状态与时延，以及故障前后的 tc qdisc 计数。实验结束时删除 qdisc 或恢复专用链路。私有 PID 命名空间负责异常退出后的进程回收。

该程序用于运行和验收网络机制。单样本不形成性能估计。概率型故障模式的实际分布和性能对照留待综合实验。
