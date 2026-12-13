---
type: feat
scope: vision
packages:
  python@neobot-app: minor
---

原生视觉自动图片改为「总数阈值」：`chat.native_vision_total_image_threshold`（默认 10）内全部自动加载，超过阈值或设为 0 时一张都不加载，只给正文原位 `[image-context:消息ID:图片序号]` 标记与附录坐标元数据，由 Agent 用 `image_context__add_image` 按需加载；旧配置项 `native_vision_default_image_count` 经 0.11.4 迁移与字段别名自动转成新字段并保留原值。
