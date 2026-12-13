---
type: fix
scope: skills
packages:
  python@neobot-app: patch
---

`balance_query` 不再无条件注册：只有至少一个模型配置了含可解析 URL 的 `balance_query_hint` 时才注册，工具也只能请求这些 hint 中出现的主机；未配置 hint 或解析不出 URL 时不会生成技能，启动/重载还会删除已生成的 `data/skills/balance-query/SKILL.md`。保留原技能名与 `agent.skill.disabled_skills` 黑名单语义。
