---
type: fix
scope: chat
packages:
  python@neobot-app: patch
  python@neobot-contracts: minor
---

命令回复现在会作为 Bot 自身发言写入模型上下文（`chat.sent_history`）：命令/插件已经发到群里的结果不再对主 Agent 隐形，模型不会为了接话把同一批数据重新查一遍。新增 `neobot_contracts.ports.history` 的 `SentHistoryPort` / `SentRecord`，由 `SentHistoryRecorder` 负责入队、脱敏、截断与异步落盘；写入失败不影响发送路径。插件 `ctx.send` 直发链路仍保持原行为，接入放到后续改动。
