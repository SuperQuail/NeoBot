---
type: fix
scope: adapter
packages:
  python@neobot-adapter: patch
  python@neobot-app: patch
---

修复 QQ 官方机器人发送图片时过早超时或中断上传的问题。小图优先直传，分片转存按平台配置重试，群聊被动回复有效期调整为 60 分钟。绘图发送失败时返回原因，表情包仅在发送成功后计次。
