---
type: feat
scope: chat
packages:
  python@neobot-app: major
---

回复的模型调用和工具批次由 Agno 执行，保留聊天消息注入、视觉确认、权限检查和发送回执。控制台可选装 Magpie，从独立管理页配置上游，并按供应商和路由组为各用途分配模型。

回复审核、表情包确认与审批声明改为原生工具返回值：审核不再保留隐式待审状态，表情包图片经 Agno 工具媒体通道回到模型；`chat.tool_approval_required` 列出的工具会让本轮停在 Agno 的 `requires_confirmation`，由宿主审批回调决定放行或拒绝后续跑。Magpie 供应商的计费与缓存交给网关，发送类工具执行后不再自动重试模型请求，工具级超时取消。

模型配置删除 `enabled_params`、`extra_body` 与 DeepSeek 思考三项：非默认参数直接下发，旧 `deepseek_reasoning_effort` 由 0.11.5 迁移搬到顶层 `reasoning_effort` 后删键；模型分配页改成 Magpie 风格的用途/候选主从布局。生图与 TTS 也能选 Magpie 托管模型：TTS 走标准 `/audio/speech` 并跳过硅基流动专用音色上传，生图经网关原生端点转发到模型目录里的上游供应商。

工具自动审查改为确定性风险路由 + 独立提示词分区 + 只读审查工具，低风险直接放行，只对沙箱越界、宿主执行、破坏性删除等高风险调用由可配置审查模型裁决。

提示词改为只追加的前缀稳定结构（动态上下文移出 system、append 在历史之后）；机器人自己的发送动作（onebot__call、图片/文件/表情/戳一戳/群管理等）统一记录并在下一轮可见；模型的 tool call、工具结果与 reasoning/thinking 按 provider 能力完整回放；补齐 OpenAI/Anthropic 缓存命中统计。

上下文机制：聊天记录超过阈值（默认 500 条）时不再直接抛弃，在管线重建时把最早的 60% 与旧总结压缩成不超过 1 万字的历史总结注入；聊天管线不再按回复次数销毁，只在静默超时（默认 4 小时）后重建；时间戳改为参考 DeepSeek harness 的时间上下文（ISO 时间+时区+经过时长+刷新间隔）。

历史压缩改为 4 小时静默销毁管线时的后台静默滚动总结（保留最近 200 条，总结仅在内存、重启清空，复用自动记忆压缩指令）；压缩不再设本地截止时间；删除管线寿命/成本续用/CacheCalculator 等失效配置并迁移清理；精简部分冗余测试；补充文件编辑工具对比评估。

上下文窗口策略改为以模型提供的 `context_window`（Magpie `/v1/models`）为基准，群聊/私聊/预热共用：达到 80% 自动总结，压缩后仍大于 60% 丢弃 reasoning，仍不满足则对全部聊天消息做一次不保留原始上下文的完整总结；移除私聊 `private_chat_max_tokens` token 预算。文件编辑工具完成读取瘦身与输出预算、CRLF/EOL 归一还原、非 UTF-8/二进制闭环、编辑 diff 回执与多段编辑等优化；历史总结补齐工具调用参数/结果与 reasoning 内容，最近 200 条保持原文。

配置精简（0.11.8）：删除死配置/空段，合并 OneBot 审查设置到 `agent.tools`，把内部调参收为代码常量（好感度上下限固定 ±1000、COT 只保留总开关等），迁移旧配置并保留退役值快照。

Magpie 下载体验：面板增加实时下载进度条、速度/字节/镜像尝试提示与取消按钮；下载器改为 4 路 Range 分段并行（不支持 Range 自动回退单流），并修正 User-Agent 以兼容 ghfast 等镜像；内置镜像扩充到 10 个（新增 edgeone/gh-proxy.org/hk.gh-proxy.org/gh.monlor.com/gh.catmak.name/ghp.keleyaa.com/cdn.gh-proxy.org，官方源移到自动回退末尾）；Windows 上为 Magpie 子进程附加 KILL_ON_JOB_CLOSE Job Object，Bot 进程退出/被强杀时 Magpie 会随系统自动终止，不再残留占用 9982/9983；模型分配页增加「一键转为 Magpie 托管」，按 Magpie 目录生成新条目并同步改写调用方模型引用、清理旧原生条目；面板后端对旧哈希资源名提供唯一前缀映射，避免构建更新后旧标签页懒加载 chunk 失败。
