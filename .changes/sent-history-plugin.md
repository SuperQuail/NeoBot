---
type: feat
scope: chat
packages:
  python@neobot-app: minor
  python@neobot-contracts: minor
  python@neobot-modloader: minor
---

插件发送（`ctx.send` / `ctx.reply` / `send_image` / `send_audio`）现在可以进入模型上下文，并提供 `ctx.history.record/note` 手动补记与只告知入口。写入策略由 `chat.sent_history.plugin_writes`（出厂 `default_off`）、`record_proactive`、`exclude_plugins` 控制；`never` 同时禁止消息与 note。模型工具调用内部由插件自动发出的消息不重复记录，显式 `record=True` 的手动补记除外。
