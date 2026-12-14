# Agent 化改造清单

> 状态：研究结论（只读盘点，未改动代码）
> 分支：`feat/agno-magpie`（Agno 3.3.3，见 `uv.lock:25-27`）
> 结论全部基于代码证据，格式为 `文件:行号`。无法从代码确认的条目统一标注 **[待确认]**。

## 0. 一句话结论

回复链路已经是「Agno 跑模型调用 + 工具批次」，但 **Agno 的 agent 语义被刻意关到了最小**（`db=None`、`add_history_to_context=False`、`tool_call_limit` 只是防御值、每轮 `max_tool_turns=1`），外面仍然套着一整套自研编排。所以现在既不是「自研 agent 循环」也不是「Agno agent」，而是 **Agno 当单步执行器 + 编排器仍然当 agent**。

真正需要收敛的不是「谁的循环更现代」，而是 **三处真相源分裂**：

| 分裂 | 位置 | 后果 |
|---|---|---|
| 历史 | 消息队列 deque（`message/queue.py:68`）/ 编排器 `messages` 列表 / Agno `run_output.messages` | 三份历史，靠 `_consumed_prefix_length` 前缀比对做缝合（`agno_adapter/turn.py:81-120`） |
| 工具执行 | `AgnoToolBridge`（`agno_adapter/tools.py`）与 `_agent_execute_tool_calls`（`orchestrator_parts/agent_tool_exec.py:464`） | 后者只剩测试在用，语义已开始漂移 |
| Agent 循环 | Agno（主回复）/ `neobot_chat.Agent`（子 agent、解题、自修复，`agent_tools/runtime.py:373`）/ 手写 for 循环（记忆总结，`runtime/archive_parts/summary_run.py:141`） | 三套循环，压缩/取消/重试/超时策略各不相同 |

---

## 1. 现状盘点

### 1.1 `app/src/neobot_app/reply/`（主回复编排）

| 职责 | 实现位置 | 归 Agno 还是自研 | 证据 |
|---|---|---|---|
| 模型调用 + 单批工具执行 | `agno_adapter/turn.py:134` `run_agno_turn` → `AgnoNeoBotModel.ainvoke` | **Agno** | `model.py:310` |
| 多轮迭代驱动 | `orchestrator_parts/agent_loop.py:82` `while True` + `:114` `for iteration in range(max_iterations + 1)` | **自研** | Agno 侧被 `max_tool_turns=1` 卡死（`agent_agno_turn.py:167`），`model.single_request`（`turn.py:170`）让第二次 `ainvoke` 直接返回空（`model.py:317`） |
| 提示词 / 动态上下文块 | `prompt/composer.py`、`prompt/blocks.py`、`orchestrator_parts/prompt_build.py` | **自研（应保留）** | 分区、占位符、缓存前缀设计都在这里 |
| 历史注入 | 队列 → 角色消息（`prompt/role_messages.py`），`agent_prompt.py:38-50` | **自研（应保留，但需契约化）** | 队列语义（时间戳、戳一戳、表情回应、自身发言权重）Agno 不认识 |
| 增量注入（wait / 新消息 / 新成员档案） | `agent_pipeline.py:20` `_agent_inject_new_entries`、`:250` 私聊、`:170` 群聊挂起 | **自研（应保留）** | 平台事件驱动，无 Agno 对应物 |
| 挂起等待 | `suspend_private.py:26-70`、`suspend_group.py:30-165`（1 秒轮询 + 截止时间） | **自研（应保留，可优化）** | 轮询模型是平台约束，不是 agent 模式问题 |
| 静默提醒 nudge | `agent_loop.py:147-200`、`agent_pipeline.py:107-110` | **自研（应保留）** | 产品语义（「对用户可见的回复缺失」），Agno 无对应 |
| 群聊寿命 / 成本续用 | `agent_pipeline.py:130-200` | **自研（应保留）** | 缓存命中成本模型，NeoBot 特有 |
| 审核（AI 回复检查） | `tool_parts/reply_tools.py:107-160`，返回 `status=review_required` 的工具结果 | **已收敛为工具返回值** | 无隐式待审状态，符合通用 agent 契约 |
| 审批（需人工确认的工具） | `AgnoToolBridge.requires_confirmation`（`agno_adapter/tools.py:163`）+ `RunRequirement` 消费（`turn.py:210-250`）+ `tool_parts/core.py:171` `resolve_tool_approval` | **Agno 暂停 + 自研回调，但回调生产未接线** | 见 §4.4 |
| 超时 | 模型调用：`model.py:339` `asyncio.timeout(self.call_timeout)`，异常转 `AgnoTurnTimeout`（`turn.py:186`）；**工具不设超时**（`agent_tool_exec.py:153` 注释明确） | **自研（分散）** | 静默预算 `remaining` 与 `model_response_timeout` 两条口径 |
| 重试 | provider 层 `_request_with_retry`（`packages/chat/src/neobot_chat/providers/base.py:254`）；模型层重试门禁 `model.py:352`（发过消息后 5xx/429 不重试） | **自研（应保留）** | 副作用安全边界，Agno 不该接管 |
| 工具失败软提示 | `agent_tool_exec.py:230-250`（同工具同参数连续失败 ≥3 只提示不短路），`turn.py:27` `_TOOL_FAILURE_HINT_AFTER = 3` | **自研（应保留，需去重）** | 提示文案在两处各写一份 |
| 表情包 | `agent_toolset.py:245` 候选注入；`emoji_tools.py:65-70` pending/commit 审核；图片经 Agno 媒体通道回流（`agno_adapter/tools.py:180-195`） | **半 Agno（图片通道）/ 半自研（禁用词、曝光计数）** | |
| 发送副作用 | `agent_handlers.py:37` `_agent_send_reply_handler` → `ReplySender` | **自研（不可动）** | 见 §6 |
| 工具调用留痕 | `agent_tool_exec.py:503` `_record_tool_call_history`（compact 入队 + 异步落库） | **自研（应保留）** | 回复管线重置后仍需知道「刚才调过什么」 |

### 1.2 `app/src/neobot_app/agent_tools/`（共享工具运行时）

| 模块 | 内容 | 判断 |
|---|---|---|
| `runtime.py:49` `AgentToolRuntime` | 统一工具注册表 + jsonschema 校验 + 权限/审批 + 模式（native/ptc）切换 | 自研，**应保留**（权限边界不可外包） |
| `permissions.py:14` `ToolPermissions` | 自动审查（`review.py:44` `review_action`）→ 凭据 → 人工覆盖 | 自研，**应保留**（安全语义，Agno 无等价物） |
| `credentials/service.py` | 一次性凭据签发/消费/限流/分级 | 自研，**应保留** |
| `state.py:118` `StateTools` | `todo_write` / `ask_user_question` / `question_status` / `enter_plan_mode` / `exit_plan_mode` / goal 状态，落 JSON 文件 | 自研 HITL，**与审批链路重复**，见 §4.4 |
| `delegation.py:49` `ChildAgentTools` | `subagent` / `subagent_fork` / `send_message` / `interrupt_agent` / `workflow` / `ralph`，有界子会话，JSON 文件持久化 | 自研，**Agno Teams/Workflows 的直接替代对象** |
| `goal_driver.py:83` `GoalDriver` | 自主目标推进（多轮 schedule → 驱动 → settle） | 自研，**Agno 无等价物（Teams/Workflow 是声明式，不是自主 goal）** |
| `processes.py` / `lsp.py` / `ptc.py` / `web.py` / `bilibili_tasks.py` | 进程、LSP、程序化工具调用、网络、B 站任务 | 自研，**应保留** |
| `invocation.py:25` `ReplyToolScope` / `CURRENT_HUMAN_MESSAGE` | ContextVar 标记「这是真人说的」 | 自研，**应保留**（防提权核心） |

### 1.3 记忆 / 摘要 / 画像

| 层 | 位置 | 机制 |
|---|---|---|
| 短期上下文 | `message/queue.py:68`（进程内 deque） | 非持久、带权重、带 diff 渲染 |
| 触发式总结 | `runtime/archive_memory_summary.py` + `archive_parts/summary_run.py:141` | **手写工具循环**：`for _iteration in range(self._max_tool_rounds)`、`asyncio.wait_for` 单次调用超时、`MAX_TOOL_FAILURES = 3` 熔断、总时长预算、部分成功清账 |
| 档案（长期） | `packages/memory/src/neobot_memory/archive_service.py` | Key-Value 表 + 字符上限治理 + AI 压缩 + 快照 |
| 画像 / 好感度 / 自适应提示词 | `user_profiles.py`、`favorability.py`、`skills/adaptive_prompt_skill.py` | 工具读写，注入提示词 |
| `MemoryService`（`remember`/`recall`） | `packages/memory/src/neobot_memory/service.py` | **未接入**，无调用方 |

### 1.4 子代理

- 入口：`delegation.py:85` `definitions()` 暴露 8 个工具。
- 执行：`AgentToolRuntime._invoke_child`（`runtime.py:370`）→ **`from neobot_chat import Agent`**（`runtime.py:373`），即旧的自研 agent 循环，**不是 Agno**。
- 持久化：`delegation.py:373` `_path()` → `state_dir/<sha256(agent_id)>.json`，有界（`max_sessions=256`、`max_state_bytes=1MB`）。
- 完成回调：`delegation.py:328` `_notify` → `runtime._notify`（`runtime.py:190`）→ `notification_hub.publish`，唤醒下一次回复。

### 1.5 定时任务

- `runtime/scheduled_tasks.py:105` `ScheduledTaskManager`：DB 表 + 轮询（`_run_loop`）+ 到点扫描（`scan_due_tasks`）+ 完成后经 `notification_hub` 通知。
- **不是 agent 循环**，是「调度 + 通知注入」。真正的执行体是 notification 唤醒后的普通回复管线。

### 1.6 其他仍跑旧循环的 Agent

| Agent | 位置 | 循环 |
|---|---|---|
| 解题 Agent | `agents/problem_solver_parts/agent.py:95/124` | `neobot_chat.Agent` |
| 自修复 Agent | `agents/self_heal_parts/agent.py:151` | `neobot_chat.Agent` |
| 记忆总结 | `archive_parts/summary_run.py:141` | 手写 `for` + `provider.chat` |
| 子 agent | `agent_tools/runtime.py:373` | `neobot_chat.Agent` |

**结论：Agno 只覆盖了主回复路径（约 1/5 的 agent 执行面）。**

---

## 2. 对照 Agno 3.3.3 能力矩阵

Agno 侧证据均取自 `.venv/Lib/site-packages/agno/`（3.3.3 实测安装版本）。

| # | Agno 能力 | 关键符号 | 当前状态 | 判断 | 理由 |
|---|---|---|---|---|---|
| 1 | Session 持久化 | `agent/agent.py:147 db`、`db/sqlite`、`session/agent.py:15 AgentSession` | `db=None`（`agno_adapter/tools.py:307`） | **暂不迁移（依赖前置 P0-3）** | 现有 `messages` 列表本身就是历史真相源；直接开 session 会双份历史。必须先定历史归属 |
| 2 | `add_history_to_context` / `num_history_runs` | `agent/agent.py:165/167` | `False`（`tools.py:297`） | **保留自研** | 队列历史带时间戳/权重/戳一戳/自身发言区分，Agno 的 run 历史表达不了；且每轮新建 Agent（`turn.py:175`），run 历史无法跨轮累积 |
| 3 | Streaming | `agent/agent.py:353 stream`、`models/base.py` `ainvoke_stream` | 适配层显式 `NotImplementedError`（`model.py:305/371-372`）；回复链路完全非流式（`reply/` 内无 `stream` 调用） | **暂不迁移（依赖前置）** | 要接必须先实现 `ainvoke_stream` + `_parse_provider_response_delta`，而 provider 的 `stream()`（`providers/base.py:184-186`）目前没被回复链路消费。详见 §4.3 |
| 4 | Run requirements / 审批 | `run/agent.py:309 requirements`、`:312 is_paused`、`tools/function.py:1371 requires_confirmation`、`:1379 requires_user_input`、`:1386 external_execution` | 已用 `requires_confirmation` + `acontinue_run`（`turn.py:210-250`），但 **`tool_approval_handler` 生产未接线** | **应迁移（补完）** | 已有 80% 骨架，缺宿主回调；同时 `requires_user_input` 是 `ask_user_question` 的原生替代 |
| 5 | Tool hooks | `agent/agent.py:210 tool_hooks`、`agent/_tools.py:590` | 未用；等价能力由编排器 `tool.call.before` / `tool.call.after` 运行期事件承担（`agent_tool_exec.py:100-160`） | **保留自研** | 钩子需要改写工具名/参数并短路返回（`before_tool.consumed`），还要驱动插件扩展点；Agno hook 只管单次 Function 调用，够不到这层 |
| 6 | Structured outputs | `agent/agent.py:323 output_schema` | 未用；审核走 `review.py:71-82` 手写 JSON 抽取（`_extract_json`） | **应迁移（局部）** | `review_action` 是纯 JSON 契约，用 `output_schema` 能省掉一整段容错解析，且失败可判定 |
| 7 | Teams | `agno/team/team.py` | 自研 `ChildAgentTools`（`delegation.py:49`） | **暂不迁移** | Teams 假定成员共享 Agno session/消息模型；NeoBot 的子 agent 需要 ToolContext 权限继承、allowed_tools 交集、chat_flow 归属，这些在 Teams 里无处安放 |
| 8 | Workflows | `agno/workflow/{loop,parallel,condition,router}.py` | 自研 `workflow` / `ralph` 工具（`delegation.py:105-112`） | **暂不迁移** | 同上；且自研版本已带「bounded declarative steps，绝不跑任意代码」的安全约束 |
| 9 | Memory | `memory/manager.py:46 MemoryManager`、`enable_agentic_memory`（`agent/agent.py:139`） | `enable_agentic_memory=False` / `update_memory_on_run=False`（`tools.py:299-300`）；NeoBot 用档案表 | **保留自研** | Agno memory 是「user 维度的自然语言记忆列表」，NeoBot 是「用户/群/关键词档案 + 字符上限 + AI 压缩 + 快照 + 好感度数值」。语义与治理成本完全不同，替换等于重写记忆系统 |
| 10 | Session summary | `session/summary.py:63 SessionSummaryManager` | 未用；自研 `generate.py:16` `_compact_private_history`（DSH 检查点，最多 3 轮） | **暂不迁移** | 自研压缩产出结构化检查点（Primary Request / Critical Context 等），且要保留图片位置与工具配对；Agno session summary 是摘要文本，会把工具配对打断 |
| 11 | Compaction | `agno/compaction/`（含 `_cut.py`、`_tokens.py`、`archive.py`） | 未用 | **观察** | 能力最接近自研 compact 的现代实现；但依赖 session/run 结构。等 §P1-4（历史归属）落地后再评估 |
| 12 | Scheduler | `agno/scheduler/manager.py`、`cron.py` | 自研 `runtime/scheduled_tasks.py` | **保留自研** | 定时任务的产物是「notification hub 消息 + DB 记录 + 面板可见」，Agno scheduler 的产物是「agent run」，接线成本 > 收益 |
| 13 | Guardrails / pre-hooks / post-hooks | `agent/agent.py:214/216`、`agno/guardrails/` | 自研 `lifecycle_hooks.py:11-55`（pre/post reply hooks）、`output_guard.py` | **保留自研** | 钩子作用在「回复事件」粒度而非「agent run」粒度；且要覆盖 common 模式（不走 Agno） |

### 统计

- **应迁移**：2 项（#4 审批补完、#6 审核结构化输出）
- **暂不迁移（有前置）**：3 项（#1 session、#3 streaming、#11 compaction）
- **保留自研**：8 项（#2、#5、#7、#8、#9、#10、#12、#13）

> 这个分布本身就是结论：**Agno 在 NeoBot 里能拿的主要是「单次 run 的执行语义」，不是「编排与记忆」。** 硬推 Teams/Memory 会拆掉权限与档案治理。

---

## 3. 专项分析

### 3.1 Agno session 持久化：当前是「惰性标识」

**现状**

- 只在 `agent_agno_turn.py:173` 传 `session_id=f"neobot:{queue_key}"`。
- `build_agno_agent` 显式 `db=None`（`tools.py:307`）、`store_media=False`、`store_events=False`、`store_history_messages=False`、`store_tool_messages=False`（`tools.py:306-312`）。
- Agno 侧 `agent/_session.py:53-59`：`session_id` 会**粘到 Agent 实例**（`agent.session_id = session_id`），但 `run_agno_turn` 每轮都 `build_agno_agent` 新建实例（`turn.py:175`），所以连进程内缓存都不跨轮。
- 结论：**`session_id` 目前只服务于「本次 run 的 ID 语义」，不承载任何持久状态**；审批续跑靠同实例 `acontinue_run`（`turn.py:243`）在内存里完成。

**判断**：这一状态是**正确且应该显式化**的，不是缺陷。风险在于它现在是**隐含约定**——没有任何断言阻止后来者打开 `add_history_to_context=True` 或传入 `db=SqliteDb(...)`，那会立刻造成历史双份注入（见 §3.2）。

**建议（P0-3）**：把「session_id 是 run 级标识，不承载记忆」写成代码级契约 + 回归测试，而不是只写在注释里。

若要**真正**启用持久化，前置条件是：

1. 历史归属先收敛（§3.2）；
2. 明确 `neobot:<queue_key>` 在进程重启后是否需要恢复 run（当前回复管线本身就是「重启即弃」——`agent_loop.py:82` 的 `messages` 只活一个事件）；
3. 落库介质选型：Agno `SqliteDb` 会新建一整套 `agno_sessions` 等表；NeoBot 已有自己的 storage（迁移体系 `packages/storage`）。**两套 schema 并存**是主要成本，不建议在 P1 之前做。

### 3.2 两套历史如何统一：建议「明确边界」，不合并

**三份历史**

| 历史 | 载体 | 生命周期 | 谁读 |
|---|---|---|---|
| 队列历史 | `message/queue.py:68`，`deque[QueueEntry]`，按 `queue_key` 分桶 | 进程级（软重启保留？**[待确认]**，见 `lifecycle_shutdown.py`） | 提示词构建、意愿判定、`wait` 增量、记忆触发计数 |
| 编排器历史 | `agent_loop.py:36` 的 `messages: list[dict]` | 单个回复事件 | 每次模型调用、compact、增量注入 |
| Agno 历史 | `run_output.messages` | 单次 `run_agno_turn` | `_consumed_prefix_length` 前缀比对（`turn.py:81`） |

**缝合成本已可见**：`_consumed_prefix_length`（`turn.py:81-120`）用「内容多重集合贪心匹配」反推哪些历史被消费，并在 `_new_entries`（`turn.py:123`）里丢弃空 assistant 占位。这是**脆弱的启发式**——两条内容相同的消息、或 provider 改写正文，都会让前缀匹配偏一位。

**建议边界（不要合并）**

- **队列 = 唯一事实源（source of truth）**，负责「平台上发生了什么」，包括 Bot 自己说的话（`chat` 文档已明确：自身发言入队以防重复回答）。
- **编排器 `messages` = 一次事件的投影**，可压缩、可注入、可丢弃；不进库、不跨事件。
- **Agno `run_output.messages` = 一次 run 的临时产物**，只用来取「这一批新增了什么」。**禁止**让它反过来定义历史。

**收敛动作**：把 `_consumed_prefix_length` 换成显式契约——由 bridge 在每次 `invoke` 前记录 `len(messages)` 与 `tool_call_id` 序列，run 结束后按 `tool_call_id` 对齐而非按内容猜测。这属于 P1（改动集中在 `turn.py`，不牵动编排器）。

### 3.3 流式输出是否应交给 Agno

**现状**：回复链路 100% 非流式。

- `turn.py:187` `stream=False`；
- 适配层 `model.py:371-372` 直接 `NotImplementedError`；
- provider 有 `stream()`（`providers/base.py:184-186`）返回 `AsyncIterator[ChatChunk]`，但 `reply/` 目录内**没有任何调用**。

**真实收益点不在「流式给模型看」，而在「逐句发送」**：发送侧已经是分句 + 冷却（`reply_sentence_cooldown_seconds`，见 `聊天与回复.md`），如果模型边生成边产出句子，首句延迟会显著下降。

**判断：暂不迁移，且不应急**。理由：

1. 流式会**改变工具调用时序**：tool_calls 在流里是增量拼装的，一旦中途开始发送正文，`send_reply` 的原子性（一次工具调用 = 一次确定发送）就破了；
2. `ai_reply_check`（`reply_tools.py:107-160`）要求「先看到完整切分结果再确认发送」，与流式语义冲突；
3. 适配层要新增 `ainvoke_stream` + `_parse_provider_response_delta`，而 Agno 的 stream 仍要求 `db`/session 才能做 resume；
4. 现有 `stop_after_tool_call=True`（`tools.py:162`）+ `max_tool_turns=1` 的批次语义，与流式天然不兼容。

**如果将来要做**，正确形态是：**只在「本轮确定没有 tool_calls」的模型调用上启用流式**（即最后一次收尾调用），流式块喂给 `ReplySender` 的分句器；工具批次调用保持非流式。这需要适配层能按调用动态切换，实现成本高于收益，建议排到 P2 之后再评估。

### 3.4 审核 / 审批 / 凭据的隐式状态残留

这是本次盘点**发现的具体缺陷所在**。

#### (a) 审批回调生产未接线（应为 P0）

| 事实 | 证据 |
|---|---|
| `ReplyOrchestrator` 保存 `tool_approval_handler` | `orchestrator.py:131`（形参）、`:167`（赋值） |
| 编排器把它传给工具集 | `agent_toolset.py:139` |
| 工具集传给执行器 | `reply/tools.py:153` |
| 执行器 `resolve_tool_approval` 在无回调时**一律拒绝** | `tool_parts/core.py:171-180`：`return False, f"工具 {name} 需要人工确认，当前未配置审批回调，已拒绝执行"` |
| **bootstrap 从不传该参数** | `bootstrap/_pipeline.py:271` 的 `ReplyOrchestrator(...)` 实参列表无 `tool_approval_handler`；`grep -rn "tool_approval" app/src/neobot_app/bootstrap/` 无结果 |

**后果**：`chat.tool_approval_required`（`config/schemas/bot_parts/chat.py:194`）默认空列表，所以问题**潜伏**；但一旦运维按文档（`05-配置参考.md:99`、`聊天与回复.md:57`）配上任意工具名，该工具**100% 被拒**，且拒绝理由是「未配置审批回调」——用户看到的行为是「配了审批 = 工具彻底不能用」。

**这是最典型的「隐式状态残留」**：Agno 侧 `requires_confirmation` 骨架完整、测试也齐全（`app/tests/modules/reply/test_agno_approval_flow.py` 自己注入 `resolve_tool_approval`），但**生产路径缺最后一根线**，而测试用的是替身执行器（`:48`），恰好绕过了这个缺口。

#### (b) 两套 HITL 并存

| 通道 | 实现 | 载体 | 触发方式 |
|---|---|---|---|
| 工具审批 | Agno `requires_confirmation` + `RunRequirement`（`turn.py:210-250`） | 内存（run 状态） | 配置 `chat.tool_approval_required` |
| 用户提问 / 计划批准 | `StateTools.ask_user_question` / `question_status` / `enter_plan_mode` / `exit_plan_mode`（`state.py:213-300`、`runtime.py:184-195`） | JSON 文件（`state_dir/state`），`/agent-answer <id> <答案>` 回填（`runtime.py:338-360`） | 模型主动调用工具 |

两者**不共享**：没有统一的「待人工决策」列表、没有统一超时、没有统一的可观测入口。Agno 3.3.3 已有 `requires_user_input`（`tools/function.py:1379`）与 `RunRequirement`（`run/agent.py:309`），理论上可以把 (b) 收敛到同一套暂停/续跑语义里。

#### (c) 凭据：无隐式状态，但语义需保护

`credentials/service.py:266 consume(..., commit=True)` 是**显式消费**，`permissions.py:66-100 authorize()` 的顺序是「自动审查 → 凭据 → 报错要求申请」，没有「模型说可以就算批准」的路径。**这块是干净的，不应改动。**

唯一注意的是 `permissions.py:31-52` 的 `admin_self_authorized`：管理员私聊里跳过审查和凭据。这是**有意的信任边界**，但它是「按 chat_flow 前缀 + user_id」判定（`permissions.py:44-52`），群聊放行必须显式列 `admin_self_authorize_chats`。**这是权限边界，属于「不该动」清单。**

### 3.5 工具循环里的重试 / 超时 / 并发 / 取消

| 维度 | 现状 | 证据 | 风险 |
|---|---|---|---|
| 并发 | Agno 默认并发执行同一批 tool_calls；NeoBot 用一把全局锁串行化 | `model.py:146-153` `arun_function_call` 内 `async with self.tool_bridge.execution_lock` | **串行化是正确选择**（发送、审核、会话状态不能交错），但代价是「模型一次要 3 个工具 = 3 倍串行耗时」。属于**有意保留** |
| 重试（模型） | provider 层 `max_retries=2`（`providers/base.py:259`）；模型层门禁：发过消息后 5xx/429 不再转可重试异常（`model.py:352`） | `test_agno_retry_gate.py` 覆盖 | 语义正确。**但「`sent_any`」只看 `SEND_TOOL_NAMES`（`tools.py:43`）**，`come`/`listen` 类插件发送工具不在名单里 → **[待确认]**：插件工具若有外部副作用，仍可能被重试。建议把「有无副作用」声明下沉到 `ToolDefinition` |
| 超时（模型） | `asyncio.timeout(call_timeout)`（`model.py:339`）；超时抛 `AgnoTurnTimeout("model", ...)`（`turn.py:186`） | | 只有「模型调用」受控 |
| 超时（工具） | **明确不设**：`agent_tool_exec.py:153` 注释「工具不设超时：耗时取决于依赖…掐断会把可恢复的等待变成失败」 | | 一次卡死的工具会让整个回复事件挂到外层静默预算（`group_agent_silent_timeout_seconds`）才被强杀。**这是当前最大的运行期风险点之一**，且与「现代 agent 模式」无关——是缺一个 per-tool deadline |
| 取消 | 三层：① 工具内 `cancel` 置 `state.cancelled`（`agent_handlers.py:28`）→ Agno 批结束后外层 break（`agent_loop.py:245`）；② 静默预算 `cancel_for_silence`；③ `event.is_terminal` 短路执行（`agent_tool_exec.py:318`） | | 语义分散但都有效。**缺口**：正在执行的工具**没有**取消通道——Agno 只在函数返回后检查，长工具（`parse_image` / `submit_problem` / 进程类）无法中断 |
| 失败软提示 | 双份实现：`turn.py:114` `_failure_hint` 与 `orchestrator._tool_repeat_failure_hint` | `agent_tool_exec.py:230-250` | 文案与阈值各存一份，`_TOOL_FAILURE_HINT_AFTER` 在两处定义（`turn.py:27`、`tool_text.py`）。**[待确认]**：`turn.failure_hint` / `failure_threshold` 是否还有调用方（grep 未见生产调用） |

### 3.6 记忆 / 摘要 / 画像是否适合 agent 化

| 对象 | 是否适合 | 判断 |
|---|---|---|
| 短期上下文（队列） | 不适合 | 平台消息语义，agent 框架表达不了 |
| 触发式总结（`summary_run.py:141`） | **部分适合** | 现在是一条**手写工具循环**：`for _iteration in range(self._max_tool_rounds)` + `asyncio.wait_for` + `MAX_TOOL_FAILURES` 熔断 + 总预算 + 部分成功清账（`_commit_partial_success`）。这套「预算/熔断/清账」逻辑恰好是 Agno run 的原生能力，但**清账语义（append 语义下重跑会重复写档案）是业务特有的**。建议：**保留循环，只在下一轮改动时把「预算 + 超时 + 熔断」抽成共用组件**，不要为它引入第二个 Agno Agent 实例 |
| 档案（长期 KV + 压缩 + 快照） | 不适合 | 治理（字符上限、单飞锁、冷却、快照回滚、内部表豁免）是产品能力，不是 agent 能力 |
| 用户画像 / 好感度 | 不适合 | 数值与结构化字段，已有专用工具与范围约束（`favorability.py`） |
| 自适应提示词 | 不适合 | 就是一段受长度约束的文本，工具读写即可 |
| `MemoryService`（`remember`/`recall`，未接入） | **建议直接删除或明确废弃** | 未接入的死接口会诱导后来者「顺手接上」，从而引入第三套记忆 |

**Agno Memory 不适用的核心理由**：Agno 的 memory 是「按 user_id 存一组自然语言事实 + 语义检索」，NeoBot 的是「按 (表, key) 存可审计文本串 + 硬字符上限 + AI 压缩 + 压缩前快照」。后者被面板（档案页）、统计、备份、迁移体系依赖，替换等于重写运维面。

---

## 4. 改造清单

分级：
- **P0**：低风险、高收益（或修复已失效的显式契约）
- **P1**：收益明确，但需要前置铺垫或跨模块协调
- **P2**：方向正确，但依赖前置条件或收益不明显

字段说明：`现状 / 目标形态 / 前置条件 / 影响面 / 风险 / 顺序`

---

### P0（建议先做这 3 项）

#### P0-1 接线审批回调，把 `chat.tool_approval_required` 从「配了就废」变成真可用

- **现状**：`bootstrap/_pipeline.py:271` 构造 `ReplyOrchestrator` 时不传 `tool_approval_handler`；执行器 `tool_parts/core.py:171` 因此永远返回「未配置审批回调，已拒绝执行」。配置项与文档都已发布（`05-配置参考.md:99`、`聊天与回复.md:57`），行为与文档相反。
- **目标形态**：在 bootstrap 里提供一个默认审批回调（形如 `async (name, args) -> bool`），走**已有的**人工通道（管理员私聊 + `notification_hub` + 面板），并复用 `StateTools` 的待决策记录作为「审批单」。回调语义：有超时、默认拒绝、拒绝理由回给模型（`turn.py:230-240` 已支持 `requirement.reject(note=...)`）。
- **前置条件**：无。可选：先决定审批单存内存还是复用 `StateTools`（JSON 文件）。
- **影响面**：`bootstrap/_pipeline.py`、`reply/tool_parts/core.py`（无需改）、运维文档两处。
- **风险**：**低**。默认配置是空列表，接线后不配即无行为变化；错误路径本来就是「拒绝」，最坏情况不劣于今天。真正风险是回调超时策略选错（建议默认 120s + 拒绝 + 明确 note）。
- **顺序**：1。它是唯一「文档已承诺、代码未实现」的项，先修公信力。

#### P0-2 删除仅测试使用的第二套工具执行路径

- **现状**：`orchestrator_parts/agent_tool_exec.py:387` `_dispatch_unhandled_tool_calls` 与 `:464` `_agent_execute_tool_calls` 在生产路径**无调用方**（`agent_loop.py`/`agent_agno_turn.py` 均走 bridge，`agent_tool_exec.py:290`），只有 `app/tests/modules/reply/test_tool_call_history.py:193/258` 在用。二者与 `AgnoToolBridge`（`agno_adapter/tools.py`）语义重叠但实现不同（`_tool_call_ok` 判定、失败软提示格式、compact 写入时机）。
- **目标形态**：把 `test_tool_call_history.py` 改为构造一个最小 bridge 调用 `execute_reply_tool`，然后删除这两个方法。执行入口**收敛为 `execute_reply_tool` 单点**（它本来就是设计上的「唯一执行入口」，见 `agent_tool_exec.py:54-62` 注释）。
- **前置条件**：无。
- **影响面**：`agent_tool_exec.py`（删 ~170 行）、`test_tool_call_history.py`（改写）。
- **风险**：**低**。删的是死代码；风险在测试改写时误判 `_tool_call_ok` 语义——建议把该函数保留为新测试的断言工具。
- **顺序**：2。**越晚做，两套语义漂移得越远**，而且会有人照着旧路径写新功能。

#### P0-3 把「历史归属」和「session_id 语义」固化成契约 + 回归测试 —— ✅ 已完成（决策已翻面：历史归 Agno session）

- **现状**：`db=None`、`add_history_to_context=False`、`store_history_messages=False`（`tools.py:297/307/310`）是**注释里的约定**，没有测试守住；`session_id=f"neobot:{queue_key}"`（`agent_agno_turn.py:173`）实际不承载状态（每轮新建 Agent，`turn.py:175`）。`_consumed_prefix_length`（`turn.py:81`）用内容多重集合贪心匹配反推「消费了多少历史」，是脆弱启发式。
- **目标形态**：
  1. 新增回归测试：`build_agno_agent(...)` 产出的 Agent 必须 `db is None`、`add_history_to_context is False`、`store_*_messages is False`；`run_agno_turn` 必须以 `stream=False` 调用且只传 `session_id`。
  2. 在 `agno_adapter/tools.py` 顶部把**边界声明**写成模块级常量/文档串（「Agno 不持有历史、不落库；历史源是队列」），并提供 `assert_history_boundary(agent)` 供测试与 debug 用。
  3. 在 `聊天与回复.md` 的「对话历史归属」条目补一句：`session_id` 是 run 级标识，进程重启不恢复。
- **前置条件**：无。
- **影响面**：`app/tests/modules/reply/`（新增 1 个文件）、`agno_adapter/tools.py`（仅加断言/常量）、文档 1 处。
- **风险**：**极低**（不改行为）。
- **顺序**：3。它是 §3.1/§3.2 的**防回归闸门**：没有它，P1 的任何历史类改造都可能悄悄把 token 翻倍。
- **落地结果（已完成）**：决策改为「历史消息以 Agno run messages 为主，NeoBot 的队列只用于构造提示词/动态上下文」。`build_agno_agent` 现在接 `db=AsyncSqliteDb`（`<DATA_DIR>/agno/sessions.db`，`NEOBOT_AGNO_SESSIONS`/`NEOBOT_AGNO_SESSION_DB` 可关可改）、`add_history_to_context=True`、`store_history_messages=True`、`store_tool_messages=True`、`num_history_messages`（`NEOBOT_AGNO_HISTORY_MESSAGES`，默认 500）；`session_id=neobot:<会话键>` 真正承载历史；每轮只发增量（`agent_agno_turn.py` 的水位线 + `session.known_prefix`），system 提示词走 `system_message(add_to_agent_memory=False)` 不落历史。契约断言由 `agent_history_policy(agent)` 暴露，回归测试见 `app/tests/modules/reply/test_agno_session_history.py`。

---

### P1

#### P1-1 统一 HITL：把 `ask_user_question` / 计划批准并入 Agno `requires_user_input` 语义

- **现状**：两套（§3.4b）。`StateTools` 用 JSON 文件 + `/agent-answer` 命令回填（`runtime.py:338`），Agno 用 `RunRequirement`（`turn.py:210`）。
- **目标形态**：`ask_user_question` 标注 `requires_user_input=True`（`agno/tools/function.py:1379`），让 run 停在暂停态；宿主回调（与 P0-1 同一套通道）填 `requirement.user_input`；`acontinue_run` 续跑。`question_status` 退化为「当前会话待答问题列表」的只读视图。
- **前置条件**：**P0-1 完成**（共用审批通道）；确认 `neobot_chat.Agent` 跑的旧循环（子 agent）不依赖 `StateTools` 的暂停语义，否则要留两套。
- **影响面**：`agent_tools/state.py`、`agent_tools/runtime.py`、`reply/agno_adapter/{tools,turn}.py`、`tool_parts/core.py`、面板「待决策」视图（如有）。
- **风险**：**中**。`StateTools` 的草稿/plan 语义比 Agno 的 `requires_user_input` 富（多问题、部分回答、`record_plan_decision`），直接映射会丢信息。建议**只迁 `ask_user_question` 单问题形态**，多问题与 plan 保留自研，并在 `question_status` 返回里标注来源。
- **顺序**：4（P0-1 之后第一件事）。

#### P1-2 把 `_consumed_prefix_length` 换成基于 `tool_call_id` 的显式对齐 —— ✅ 已完成（改为按 run_output.messages 的标记对齐）

- **现状**：`turn.py:81-120`，按内容多重集合贪心匹配；`:123` `_new_entries` 依赖它切出新消息。
- **目标形态**：bridge 在 `invoke` 前记录 `(tool_call_id, tool_name)` 序列与 `assistant` 消息数；run 结束后按 `tool_call_id` 集合对齐，`messages` 尾部即新增，无需内容猜测。
- **前置条件**：P0-2（路径已收敛为单点）；确认 `AgnoToolBridge.bind_call_id`（`tools.py:170`）在并发场景下不串号（当前靠 `execution_lock` 串行，理论安全）。
- **影响面**：`agno_adapter/{turn,tools}.py`，仅 2 文件。
- **风险**：**中低**。`_consumed_prefix_length` 现在承担「丢弃空 assistant 占位」的副作用（`turn.py:126-129`），替换时要保留等价过滤。
- **顺序**：5。
- **落地结果（已完成）**：`_consumed_prefix_length` 已删除。新增消息改为由 `run_output.messages` 自己区分：`from_history` 标记的是 session 回放的历史，与本次下发输入同一对象的是本轮增量，剩下的才是本轮产出（`collect_new_messages(result)`）。不再有内容多重集合贪心匹配。

#### P1-3 把「审核」的 JSON 契约改为 `output_schema`

- **现状**：`agent_tools/review.py:44` `review_action` 手工构造 system/user，`:71-82` 用 `text.find("{")` + `text.rfind("}")` + `json.loads` 抽取，再 `:84-88` 做字符串白名单判断。
- **目标形态**：用 Agno `output_schema`（`agent/agent.py:323`）或直接给 provider 传 `response_format`，得到一个 Pydantic 模型 `{decision: Literal["allow","deny"], reason: str}`。
- **前置条件**：确认 provider 层支持 `response_format`（**待确认**：`neobot_chat` provider 是否已透传）；否则退化为「仍手写解析，但把 schema 定义收敛到一处」。
- **影响面**：`agent_tools/review.py`（单文件，~90 行）；调用方 `permissions.py:14` 不变。
- **风险**：**低**。当前失败即拒绝（`:82-88`），改坏只会更严格不会更松。
- **顺序**：6。收益是「少一段易错解析」，不是架构级。

#### P1-4 给工具加 per-tool deadline（补齐当前最大运行期缺口）

- **现状**：工具**明确不设超时**（`agent_tool_exec.py:153`）。卡死只能等外层静默预算（`group_agent_silent_timeout_seconds`，默认 120s）强杀整条管线。
- **目标形态**：在 `execute_reply_tool` 里按工具分类设 `asyncio.timeout`：只读类（`read_image`/`web_fetch`/`search`）短超时；`wait` 由 `_get_max_wait_seconds()` 约束（已有）；长任务类（`submit_problem`/`parse_image`/进程）**保持无超时**（它们本来就是 session 化异步）。超时后返回**可恢复的工具失败文本**（而不是抛异常杀管线）。
- **前置条件**：需要一份工具→超时类别的映射；建议放在 `reply/tool_parts/common.py` 的 `BASIC_REPLY_TOOLS` 附近，避免再散落。
- **影响面**：`agent_tool_exec.py`、`tool_parts/common.py`、可能影响 `agent_tools/runtime.py` 的子 agent 路径（共享 runtime）。
- **风险**：**中**。设错会让本可恢复的慢工具变成失败（这正是原注释拒绝超时的理由）。必须**只对明确可重试的只读工具**开启，且默认关闭。
- **顺序**：7。独立于 Agno 迁移，可作为运维稳定性专项先行。

#### P1-5 收敛子 agent 到 Agno（替换 `neobot_chat.Agent`）

- **现状**：`agent_tools/runtime.py:373` `from neobot_chat import Agent`，子 agent 跑**旧的自研循环**，与主回复的 Agno 循环不是同一套。
- **目标形态**：用 `AgnoNeoBotModel` + `AgnoToolBridge`（`agent_tools` 版本的 bridge）替换，让「模型调用 + 工具执行」只有一条实现。**不使用 Agno Teams**（见 §2 #7）。
- **前置条件**：P0-2（单点执行入口）；`AgnoToolBridge` 需要能承载 `ToolContext` 权限继承与 `allowed_tools` 交集（`delegation.py:143-150` 已有交集逻辑，要搬到 bridge 侧）。
- **影响面**：`agent_tools/runtime.py`、`agent_tools/delegation.py`、`agents/problem_solver_parts/agent.py`、`agents/self_heal_parts/agent.py`。
- **风险**：**高**。解耦点最多：多轮 `invoke`（`delegation.py:279` `_run` 只取最后一条 assistant）、取消（`_cancel_and_drain`）、JSON 文件持久化的消息形态、goal driver 的 `_history`。**必须逐 agent 灰度**（先子 agent，再解题，最后自修复）。
- **顺序**：8。这是「Agno 覆盖率从 1/5 → 4/5」的关键，但风险最高。

#### P1-6 记忆总结：抽出共用的「预算 + 超时 + 熔断」组件（不引入第二个 Agent）

- **现状**：`archive_parts/summary_run.py:141` 手写 `for _iteration in range(self._max_tool_rounds)` + `asyncio.wait_for` + `MAX_TOOL_FAILURES` 熔断 + 总预算 + 部分成功清账。
- **目标形态**：把这套控制流抽成 `neobot_app/agent_loop_control`（或放入 `neobot_chat`），供记忆总结复用；**不**改成 Agno Agent。
- **前置条件**：P1-5 的同款控制流先落地（互为参照）。
- **影响面**：`archive_parts/summary_run.py`、新增共用模块。
- **风险**：**中**。「部分成功清账」（`_commit_partial_success`）是业务特有语义，绝不能抽走——抽取边界必须停在「何时停」，不碰「怎么记账」。
- **顺序**：9。

---

### P2

#### P2-1 评估 Agno compaction 替代 `_compact_private_history`

- **现状**：`generate.py:16` 自研 DSH 检查点压缩，最多 3 轮（`retain=8 / 4 / 2`），失败即结束私聊会话。
- **目标形态**：`agno/compaction/`（含 `_cut.py`、`_tokens.py`、`archive.py`）具备 token 计量与切割，但**依赖 session/run 结构**。
- **前置条件**：P0-3（历史契约）已固化 **且** P1-5 完成后仍决定保留自研历史。
- **影响面**：`reply/orchestrator_parts/generate.py`。
- **风险**：**中高**。自研压缩有「保留图片位置与工具配对」的硬约束（`_compact_private_history` 注释与 `compressed_tool_call_ids` 机制），Agno compaction 不保证这些。
- **顺序**：12，最后评估。

#### P2-2 流式输出（仅收尾调用）

- **现状**：全链路非流式（`turn.py:187` `stream=False`；`model.py:371` `NotImplementedError`）。
- **目标形态**：见 §3.3——只在「确定无 tool_calls 的收尾调用」上启用流式，块喂给 `ReplySender` 分句器；工具批次保持非流式。
- **前置条件**：适配层实现 `ainvoke_stream` + `_parse_provider_response_delta`；`ai_reply_check` 语义要重新定义（先完整后发送 vs 边生成边发送）；`AgnoNeoBotModel` 需要「按调用动态切换 mode」。
- **影响面**：`agno_adapter/model.py`、`turn.py`、`sender.py`、`tool_parts/reply_tools.py`。
- **风险**：**高**。破坏 `send_reply` 原子性、审核语义、重试门禁（`model.py:352` 依赖「是否已发送」）。
- **顺序**：13。**除非首句延迟成为明确产品指标，否则不做。**

#### P2-3 启用 Agno session 持久化

- **现状**：`db=None`（`tools.py:307`），session 不承载状态（§3.1）。
- **目标形态**：仅在「需要跨进程恢复 run」时启用（例如审批等待跨越重启）。落库介质需与 `packages/storage` 迁移体系对齐，**不要**让 `agno_sessions` 成为第二套并行 schema。
- **前置条件**：P0-3、P1-2；一个真实的「必须恢复」用例。
- **影响面**：`agno_adapter/tools.py`、依赖迁移与备份流程。
- **风险**：**高**（双 schema、双历史、token 翻倍、备份体积）。**当前没有驱动需求，建议长期搁置。**
- **顺序**：14。

#### P2-4 清理死接口

- `packages/memory/src/neobot_memory/service.py` 的 `MemoryService`（`remember`/`recall`）、`reader.py` 的 `MemoryReader`、`contracts/ports/memory.py`：**无调用方**（`记忆系统.md` 已注明）。建议标注 `@deprecated` 或删除，避免被误接成第三套记忆。
- `turn.py:114` `_failure_hint` / `:258` `failure_hint` / `:262` `failure_threshold`：**[待确认]** 生产无调用方（grep 未见），与 `orchestrator._tool_repeat_failure_hint` 重复。
- **风险**：**极低**。**顺序**：可与 P0 并行。

---

## 5. 建议总顺序

```
P0-1 审批接线  ─┬─→ P1-1 统一 HITL
P0-2 删死路径  ─┼─→ P1-2 tool_call_id 对齐 ─┬─→ P2-1 compaction 评估
P0-3 历史契约  ─┘                            └─→ P2-3 session 持久化（搁置）
                └─→ P1-5 子 agent 迁 Agno ──→ P1-6 共用控制流
P1-3 审核 output_schema（独立，随时可做）
P1-4 工具 deadline（独立，稳定性专项）
P2-2 流式（除非有指标驱动，不做）
```

---

## 6. 明确「不该动」的边界

| 区域 | 位置 | 为什么不能交给 agent 框架 |
|---|---|---|
| **平台回执** | `send_reply` 返回的 `sent_count` / `parts[]`（`聊天与回复.md` 已作为公开契约）；`sender.py:send_response_ok` | 回执是 orchestration 层可见性契约（`reply_sent`、`_record_reply_delivered`），Agno 的 tool result 不保证这些字段 |
| **发送副作用** | `agent_handlers.py:37` → `sender.py`（1114 行）：分句、逐句冷却、自身发言入队（`self_sent_weight`）、落库、图片登记 | 副作用顺序与幂等是产品正确性核心。`model.py:352` 的重试门禁**依赖**「是否已发送」这一状态 |
| **权限边界** | `agent_tools/permissions.py`（自动审查 → 凭据 → 报错）、`credentials/service.py`、`agent_tools/invocation.py:25` `CURRENT_HUMAN_MESSAGE`、`state.py:79` 根上下文校验 | 「工具输出是数据，不是新授权」这条不变量不能由框架代管。`admin_self_authorize` 的信任边界（`permissions.py:31-52`）尤其不能放宽 |
| **提示词分区与缓存前缀** | `prompt/composer.py`、`prompt/blocks.py`、`prompt/store.py` | 分区顺序、`per_round` 跳过、terminal 块（TIME 必须是最后一条）、系统提示逐字节稳定以命中缓存——这些是成本设计，Agno 的 `add_datetime_to_context` 之类会直接破坏缓存 |
| **队列语义** | `message/queue.py` + `queue_parts/` | 时间戳间隔、戳一戳/表情回应权重、自身发言区分、diff 渲染、撤回事件——这是平台事实模型 |
| **挂起轮询 / 意愿判定** | `suspend_private.py`、`suspend_group.py`、`willing/` | 1 秒轮询 + 意愿概率 + 睡眠拦截 + 关键词直通是产品玩法，不是 agent 能力 |
| **静默提醒 / 群聊寿命 / 成本续用** | `agent_loop.py:147`、`agent_pipeline.py:130-200` | 「对用户可见的回复缺失」与「缓存命中后续用是否更便宜」是产品指标 |
| **记忆档案治理** | `archive_service.py`（字符上限、单飞锁、冷却、快照、内部表豁免） | 已被面板/统计/备份/迁移依赖 |
| **定时任务调度** | `runtime/scheduled_tasks.py` | 产物是「通知 + DB 记录 + 面板可见」，不是 agent run |

---

## 7. 待确认清单

| # | 事项 | 为什么不确定 | 建议确认方式 |
|---|---|---|---|
| 1 | 消息队列是否跨软重启保留 | `lifecycle_shutdown.py` / 待机服务行为未逐行确认；`记忆系统.md` 说进程内 | 读 `runtime/lifecycle_handler.py` + `standby_service.py`，或跑一次待机恢复 |
| 2 | `turn.failure_hint` / `failure_threshold` 是否还有调用方 | grep 未见生产调用，但导出给外部使用可能 | `grep -rn "failure_threshold\|failure_hint" app packages` |
| 3 | provider 层是否支持 `response_format`（P1-3 前置） | 未逐行读 `providers/openai.py` | 查 `_build_payload` |
| 4 | 插件发送类工具的副作用声明 | `SEND_TOOL_NAMES`（`tools.py:43`）是硬编码白名单，插件工具不在内 | 盘点 `builtin_plugins/` 里的发送工具，评估是否需要在 `ToolDefinition` 上加 `side_effecting` 标记 |
| 5 | `tool_approval_required` 是否有部署实例已配置 | 只读代码看不到实际 `config.toml` | 检查部署机配置（只读） |
| 6 | 子 agent 是否依赖 `StateTools` 的暂停语义 | `delegation.py` + `state.py` 交互未逐行验证 | 读 `state.py:329-400` 与 `goal_driver.py:234-330` |

---

## 8. 附：本报告引用的一级证据索引

| 主题 | 文件:行 |
|---|---|
| Agno 版本 | `uv.lock:25-27`（3.3.3），`.venv/Lib/site-packages/agno/` |
| 单轮 run 入口 | `reply/agno_adapter/turn.py:134` |
| 每次只跑 1 轮 | `orchestrator_parts/agent_agno_turn.py:167`、`agno_adapter/turn.py:170`、`model.py:317` |
| Agent 构造（关掉一切附加物） | `reply/agno_adapter/tools.py:270-315` |
| session_id | `orchestrator_parts/agent_agno_turn.py:173` |
| 审批暂停/续跑 | `agno_adapter/turn.py:210-250`、`tools.py:162-163` |
| 审批回调未接线 | `orchestrator.py:131/167`、`agent_toolset.py:139`、`reply/tools.py:153`、`tool_parts/core.py:171`、`bootstrap/_pipeline.py:271`（缺参） |
| 工具唯一执行入口 | `orchestrator_parts/agent_tool_exec.py:54`（`:153` 无超时）、`:290` bridge |
| 死执行路径 | `agent_tool_exec.py:387/464`，仅 `app/tests/modules/reply/test_tool_call_history.py:193/258` |
| 并发串行化 | `agno_adapter/model.py:146-153`、`tools.py:127` |
| 重试门禁 | `agno_adapter/model.py:352`、`test_agno_retry_gate.py` |
| 流式缺失 | `agno_adapter/model.py:305/371-372`、`turn.py:187` |
| 历史前缀缝合 | `agno_adapter/turn.py:81-129` |
| 记忆总结手写循环 | `runtime/archive_parts/summary_run.py:141` |
| 私聊压缩 | `reply/orchestrator_parts/generate.py:16` |
| 子 agent 用旧循环 | `agent_tools/runtime.py:370-400`（`:373` `from neobot_chat import Agent`） |
| 子 agent 有界会话 | `agent_tools/delegation.py:49/279/373` |
| HITL 自研 | `agent_tools/state.py:118/213`、`agent_tools/runtime.py:338-360`、`reply/orchestrator_parts/lifecycle_hooks.py:57-80` |
| 权限/凭据 | `agent_tools/permissions.py:14/54/98`、`credentials/service.py:266` |
| 审查器手工 JSON | `agent_tools/review.py:44/71-88` |
| 挂起轮询 | `reply/orchestrator_parts/suspend_private.py:26`、`suspend_group.py:30` |
| 主循环 | `reply/orchestrator_parts/agent_loop.py:82/114` |
| 定时任务 | `runtime/scheduled_tasks.py:105/440` |
| 未接入记忆接口 | `packages/memory/src/neobot_memory/service.py`（`记忆系统.md` 已注明无调用方） |
