---
type: perf
scope: storage
packages:
  python@neobot-app: patch
  python@neobot-storage: patch
---

仅在已有数据库需要升级结构时创建一次启动快照；首次建库、普通重启不再触发，升级中断重试复用原快照。
