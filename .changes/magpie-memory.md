---
type: perf
scope: magpie
packages:
  python@neobot-app: patch
---

托管 Magpie 子进程默认注入 `GOGC=50` 与 `GOMEMLIMIT=64MiB`，降低 Go 运行时常驻内存与峰值（隔离实测约下降 10–15%），不关闭任何 Magpie 功能。
