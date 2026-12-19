---
type: fix
scope: cache
packages:
  python@neobot-app: patch
---

修复 agent 会话历史被上游判 `400 invalid_request` 后无法自愈的问题：

- `known_prefix_length` 匹配中断后按尾部锚点重新对齐：非工具消息渲染差异不再把水位线截在窗口中间，同时要求重新对齐能消化会话尾部，避免新管线独立窗口把真正的新消息误判成已见；
- 上游返回 400（`invalid_request` / `Duplicate call_id`）时自动清掉该 Agno 会话并重置水位线，下一轮从干净上下文恢复，不再带着脏历史重复失败并继续写长历史。
