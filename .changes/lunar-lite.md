---
type: chore
scope: deps
packages:
  python@neobot-app: patch
---

农历换算改用 `lunar-lite`，不再依赖 `lunarcalendar` 与 `ephem`；农历文本格式不变，并修正 2089、2097 年共 60 天的农历日期。
