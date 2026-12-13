---
type: fix
scope: prompt
packages:
  python@neobot-app: patch
---

提示词构建不再把 `per_round` 块（`skill_index` / `tool_packages` / `available_skills` / `tool_restriction` / `native_vision` / `official_platform_note` / `at_mention_priority`）误记为“跳过”：这些块由回复编排器按本轮 capabilities 追加，日志里不会再出现假的“缺少能力 agent_mode / 缺少运行时内容”。
