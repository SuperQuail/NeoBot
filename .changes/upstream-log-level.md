---
type: fix
scope: logging
packages:
  python@neobot-app: patch
---

将 AI 上游异常（网络波动/超时/限流/欠费与余额不足/鉴权失败/上游 4xx·5xx/上游回包解析失败）的日志等级从 ERROR 降级为 WARNING，避免这类可重试的外部故障触发自修复；本地缺陷仍按 ERROR 记录。

- 新增 `utils/ai_upstream.py`，沿异常的 `original` / `__cause__` / `__context__` / ExceptionGroup 链检查类型、HTTP 状态码与错误文本，统一判定 AI 上游异常；
- 回复失败、生图与图库视觉解析、B 站评论/私信轮询与回复/动态日记、目标驱动器任务失败、会话工具失败、图片解析兜底按异常来源选择 WARNING/ERROR；
- 同步流程图与日志文档。
