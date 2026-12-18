---
type: fix
scope: chat
packages:
  python@neobot-app: patch
  python@neobot-chat: patch
---

修复 agent 模式回复的重复 `tool_call_id` 400：

- `known_prefix` 的消息指纹对工具消息与带 `tool_calls` 的 assistant 按调用 id 对齐，忽略队列渲染与 Agno 原文之间的正文差异，管线重建不再把已入库的一段当增量重发（根因）；
- 新增 `sanitize_tool_history`，OpenAI 兼容 / DeepSeek / Anthropic 出站前清理历史里已存在的重复或孤立工具调用，已污染会话无需改库即可恢复请求合法；
- 非 2xx 响应把截断后的响应体与消息/重复 id 统计写进 warning 日志并附到异常文本，4xx 根因不再只能靠网关日志反推。
