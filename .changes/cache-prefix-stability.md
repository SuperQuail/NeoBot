---
type: fix
scope: cache
packages:
  python@neobot-app: patch
  python@neobot-chat: patch
---

修复提示词前缀缓存命中率过低：

- Agno 会话回放超过 500 条上限后改为在管线重建点/每轮调用前主动裁到 70%（`trim_history` / `maybe_trim_history`），不再每轮滑窗；`known_prefix` 匹配改为返回窗口坐标并能容忍被裁掉的头部旧消息，水位线不再错位重发；
- history 总结检查点 `<compacted-summary>` 挪到聊天记录之后、尾部上下文之前，总结更新不再让整段历史失配；
- `skills__load_tools` 的 enum 改为全量可加载技能（不再随已加载缩小），技能激活清单按会话持久化并在管线重建后恢复，避免 tools 定义来回抖动；
- `openai_usage_fields` 在命中为 0 时也补算 `cache_miss_tokens`，0% 命中不再显示成无数据；
- 新增 Agno 层与真实编排器管线层的缓存命中率仿真测试（假数据 + 假工具调用 + 最长公共前缀命中率）。
