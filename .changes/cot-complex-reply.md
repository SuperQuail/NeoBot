---
type: feat
scope: cot
packages:
  python@neobot-app: patch
---

新增 cot 子块 `<复杂回复>`：回复前先在 think 里判断内容是否以表格、代码或复杂排版为主、或纯文本会被 `send_reply` 切得很散；需要保留排版时用 `segments` 里带 `raw:true` 的条目，内容确实很长再走 `send_long_reply`。对应新配置项 `prompt_optimizations.complex_reply`（默认开启）。
