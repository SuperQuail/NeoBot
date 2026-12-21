---
type: fix
scope: cache
packages:
  python@neobot-app: patch
---

修复活跃群聊前缀缓存命中率异常偏低：历史压缩视图补回未覆盖淘汰条目时，消息编号裁剪改为按实际渲染队列（含补回的淘汰条目）保留，避免同一 message_id 每轮重建被重新编号导致 known_prefix 失配、整段窗口重发并撞上 500 条回放上限反复裁剪。
