---
type: fix
scope: chat
packages:
  python@neobot-chat: patch
---

模型调用在 HTTP 429 限流或非流式聊天返回空 choices 数组时按退避策略重试。含首次请求共尝试至多三次，鉴权失败立即返回。
