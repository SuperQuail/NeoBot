---
type: fix
scope: models
packages:
  python@neobot-app: patch
  python@neobot-chat: patch
---

DeepSeek 推理强度按官方文档对齐：`reasoning_effort` 接受 `low` / `high` / `max`，`low` 不再被静默升级成 `high`；`minimal` / `none` 归并为 `low`、`medium` / `xhigh` 归并为 `high`。运行时映射表收敛到 `neobot_chat.reasoning` 一处，配置层与 provider 共用，避免两处各自维护再次漂移（历史配置迁移表仍是冻结的旧语义，不跟随）；面板「实际下发」文案与实际请求体一致。
