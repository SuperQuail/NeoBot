---
type: fix
scope: logging
packages:
  python@neobot-app: patch
---

修复巨型日志行的脱敏正则灾难性回溯（事件循环长卡顿）与 Windows Proactor 连接重置噪声反复唤醒自修复：

- 日志消息（≤8000 字符）、字段值（≤4000）、异常 message / traceback 改为先截断后脱敏，MB 级 aiosqlite SQL 回显不再撑爆脱敏、序列化与写盘；
- URL 内嵌凭据与 key 名前缀正则收紧量词上限，消除长串上的灾难性回溯（20 万字符消息从 >60 s 降到毫秒级）；`utils/redaction.py` 同一正则同步收紧；
- 主事件循环安装异常处理器：只忽略 `_ProactorBasePipeTransport` 等清理回调里的连接重置类异常（记一条 DEBUG），其余异常照常交给默认处理器与自修复。
