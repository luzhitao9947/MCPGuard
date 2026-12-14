# ADR U4 流式安全与响应提交点

已有 off 使用协议及资源约束下的直通。pattern 及普通 full 调用按事件执行已有检查。完整模式可在策略的 secureStreamTools 数组中指定需要延迟提交的已注册工具。新请求绑定其策略快照，动态发布后在途请求使用原选择。

受保护调用继续解析上游 SSE 的完整事件并受已有流大小、事件大小及协议约束。进度通知只用于协议接收，在该模式下不向客户端释放，也无需积累。最终业务结果最多 16 KiB，经过完整模式的输出内容和结构检查后才提交。允许的 SSE 返回一个最终事件。内容拒绝或超出保护上限时返回 HTTP 403，客户端此前尚未收到该流的 HTTP 头。已提交事件的普通流仍依照原有协议进行收尾或关闭。

Trace 记录 mcp.stream.mode、mcp.response.commit、mcp.stream.events_released、mcp.stream.result_buffer_bytes、首字节时间及请求耗时。commit 表示应用提交时点，result_buffer_bytes 是候选最终回复的序列化大小。真实峰值分配和分组时延在对应实验阶段测量。
