---
type: feat
scope: cot
packages:
  python@neobot-app: patch
---

新增 cot 子块 `<复杂回复>`：回复前判断内容是否包含多列数据、表格、代码或复杂排版，是则改用 `segments + raw:true` 或 `send_long_reply`，避免被 `send_reply` 切分；对应新配置项 `prompt_optimizations.complex_reply`（默认开启）。
