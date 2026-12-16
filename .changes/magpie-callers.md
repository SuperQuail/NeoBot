---
type: feat
scope: magpie
packages:
  python@neobot-app: minor
  python@neobot-chat: minor
---

Magpie 调用方按模块切分：通过请求时的调用方上下文把网关标记扩展为 `magpie-neobot-<module>`，Usage 分组显示 `neobot-group`（群聊）、`neobot-private`（私聊）、`neobot-image`（图片解析/视觉）、`neobot-archive`（档案总结与压缩）、`neobot-compact`（上下文/历史 compact）、`neobot-review`（审查）、`neobot-bilibili`、`neobot-draw`、`neobot-tts` 等。
