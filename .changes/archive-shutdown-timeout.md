---
type: fix
scope: memory
packages:
  python@neobot-app: patch
  python@neobot-chat: patch
---

修复关闭 Bot 时档案自动总结稳定报 `model_call_timeout`：

- 关闭收尾 `flush_all` 会把所有未达阈值的会话同时唤起，总结模型调用缺少并发上限，超过 provider 连接池（10 条）的排队会拖垮后续调用；新增进程内并发闸门（8）；
- 取消 `agent.memory.trigger.max_summary_seconds` 配置项与总时长预算：总结/压缩的手写工具循环只吃模型自身的请求超时（或显式 `model_call_timeout_seconds`），不再因剩余预算在正常推理中被 `wait_for` 腰斩；旧配置项由迁移清理；
- `NativeVisionFallbackProvider` 补齐当前生效路由的 `timeout` 代理，回退到主模型时总结不再退回 60 秒固定超时被推理中的模型掐断。
