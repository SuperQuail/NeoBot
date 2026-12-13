---
type: fix
scope: bilibili
packages:
  python@neobot-app: patch
---

B站评论/@、私信和直播一次性定时弹幕按消息累计发送返回失败次数，默认连续失败 3 次后持久化标记为无法回复，停止后续定时重试。新增 bilibili.max_send_failures 配置，兼容旧配置和旧去重状态。模型生成异常及发送抛异常保留原有重试语义，合并私信分别记录每条消息的失败次数。
