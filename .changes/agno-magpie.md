---
type: feat
scope: chat
packages:
  python@neobot-app: minor
---

回复的模型调用和工具批次由 Agno 执行，保留聊天消息注入、视觉确认、权限检查和发送回执。控制台可选装 Magpie，从独立管理页配置上游，并按供应商和路由组为各用途分配模型。

回复审核、表情包确认与审批声明改为原生工具返回值：审核不再保留隐式待审状态，表情包图片经 Agno 工具媒体通道回到模型；`chat.tool_approval_required` 列出的工具会让本轮停在 Agno 的 `requires_confirmation`，由宿主审批回调决定放行或拒绝后续跑。Magpie 供应商的计费与缓存交给网关，发送类工具执行后不再自动重试模型请求，工具级超时取消。
