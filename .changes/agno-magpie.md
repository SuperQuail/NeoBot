---
type: feat
scope: chat
packages:
  python@neobot-app: minor
---

回复的模型调用和工具批次由 Agno 执行，保留聊天消息注入、视觉确认、权限检查和发送回执。控制台可选装 Magpie，从独立管理页配置上游，并按供应商和路由组为各用途分配模型。

回复审核、表情包确认与审批声明改为原生工具返回值：审核不再保留隐式待审状态，表情包图片经 Agno 工具媒体通道回到模型；`chat.tool_approval_required` 列出的工具会让本轮停在 Agno 的 `requires_confirmation`，由宿主审批回调决定放行或拒绝后续跑。Magpie 供应商的计费与缓存交给网关，发送类工具执行后不再自动重试模型请求，工具级超时取消。

模型配置删除 `enabled_params`、`extra_body` 与 DeepSeek 思考三项：非默认参数直接下发，旧 `deepseek_reasoning_effort` 由 0.11.5 迁移搬到顶层 `reasoning_effort` 后删键；模型分配页改成 Magpie 风格的用途/候选主从布局。生图与 TTS 也能选 Magpie 托管模型：TTS 走标准 `/audio/speech` 并跳过硅基流动专用音色上传，生图经网关原生端点转发到模型目录里的上游供应商。

工具自动审查改为确定性风险路由 + 独立提示词分区 + 只读审查工具，低风险直接放行，只对沙箱越界、宿主执行、破坏性删除等高风险调用由可配置审查模型裁决。

提示词改为只追加的前缀稳定结构（动态上下文移出 system、append 在历史之后）；机器人自己的发送动作（onebot__call、图片/文件/表情/戳一戳/群管理等）统一记录并在下一轮可见；模型的 tool call、工具结果与 reasoning/thinking 按 provider 能力完整回放；补齐 OpenAI/Anthropic 缓存命中统计。

上下文机制：聊天记录超过阈值（默认 500 条）时不再直接抛弃，在管线重建时把最早的 60% 与旧总结压缩成不超过 1 万字的历史总结注入；聊天管线不再按回复次数销毁，只在静默超时（默认 4 小时）后重建；时间戳改为参考 DeepSeek harness 的时间上下文（ISO 时间+时区+经过时长+刷新间隔）。
