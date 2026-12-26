# Agent 与模型路由

NeoBot 的核心是一个多 Agent 系统：主回复 Agent 负责对话与任务编排，多个专职子 Agent 负责特定领域任务，所有 Agent 通过模型编号路由到不同配置的 LLM。

## 模型库与调用方（`models` 配置）

模型**单独存储**在模型库 `[[models.registry]]`，每个条目（`ModelDefinition`）包含：

- `key`：调用方引用名（唯一，字母/数字/下划线/点/短横线）
- `description`：用途说明（生图模型还会作为 Agent 选择依据）
- `provider`：供应商（DeepSeek / OpenAI / Anthropic / 硅基流动 SiliconFlow …）
- `model_name`：模型名
- `reasoning_effort`：**顶层推理强度**（可选，默认空 = 不单独下发）。OpenAI 系取值 `none`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max` 下发请求体 `reasoning_effort`；Claude 系取值 `claude:low` … `claude:max` 下发 `output_config.effort`；Anthropic 供应商普通值自动按 Claude 系。它不属于 `settings.enabled_params` 体系，填写后按 provider 归一：Anthropic 用 Claude 系、其余用 OpenAI 系；DeepSeek 官方接受 low/high/max（客户端按官方映射表归并：minimal→low、medium/xhigh→high，none 为产品约定归到 low，归并时告警）、不接受 Claude 系；生图 / TTS 模型不生效。顶层值优先于旧的 `settings.deepseek_reasoning_effort`（旧键保留兼容）。详见[配置参考](../05-配置参考.md#顶层推理强度reasoning_effort)
- `pricing`：本地成本估算（每百万 Token 输入/输出/缓存命中价格）；Magpie 条目的价格只是估算，网关另有账
- `settings`：采样参数（temperature、top_p、max_output_tokens、timeout 等）；DeepSeek 模型额外支持思考模式（`deepseek_thinking_mode`：enabled/disabled/random，`deepseek_reasoning_effort`：low/high/max，`deepseek_random_thinking_probability`）
- `native_vision`、`balance_query_hint`：原生视觉开关与该模型的余额查询方式（`balance_query` 仅在至少一个模型配置了含 URL 的 hint 时注册，工具只能请求这些主机）。`model_type = "vision"` 的图像识别模型**无需配置** `native_vision`，一律按原生视觉处理（原生视觉回退路由本就按「图片原样发送」处理）

启动时，同一平台缺少 API Key 等配置会集中显示一条摘要，列出缺失配置和不可用模型数量；逐模型、逐调用方的完整清单保留在 DEBUG 日志文件。缺配置按可用性策略降级，不作为软件异常反复报 ERROR；主回复不可用时仍会明确提示补齐模型分配与平台配置。可选 Agent 沿用主回复模型的细节记在 DEBUG，真正的 provider 构造异常仍保留错误与堆栈。

### `settings` 的语义：基础参数 vs 可选参数

`settings` 里的参数分三类，**「是否下发到请求体」由 `enabled_params` 决定**：

| 类别 | 参数 | 行为 |
|---|---|---|
| **基础参数**（常显） | `temperature` / `max_output_tokens` / `timeout_seconds` / `top_p` | 始终下发 |
| **可选参数** | `frequency_penalty` / `presence_penalty` / `image_api` / `image_reference_param` / DeepSeek 思考三项（`deepseek_thinking_mode`：enabled/disabled/random、`deepseek_reasoning_effort`：low/high/max、`deepseek_random_thinking_probability`） | **列在 `settings.enabled_params` 里才下发**；未列入的值原地保留，只是不下发（DeepSeek 思考三项例外，见下条） |
| **自定义参数** | `[models.registry.settings.extra_body]` 下的任意键值 | 始终原样并入请求体（聊天进聊天请求体、生图进生图 payload）；键名不得以 `__` 开头（内部命名空间） |

- **为什么不把未用的参数删掉**：参数值保留在配置里，面板「移除参数」只从 `enabled_params` 删名，
  重新添加即恢复，因此迁移与回退都不会丢值。
- **scope（适用范围）按归一化值判断**，不做原始字符串白名单：
  - `provider` 归一为 `deepseek` / `openai` / `anthropic`（其它名字按 OpenAI 兼容处理）；
    `DeepSeek`、`deepseek-offical`、`deepseek_official` 命中同一条 DeepSeek 规则。
  - `model_type` 小写归一（未知值原样保留）。
  - `frequency_penalty` / `presence_penalty` 只适用于 `openai` / `deepseek`
    （Anthropic provider 不接受这两项）；`image_api` / `image_reference_param` 只适用于
    `model_type = "image"`；DeepSeek 思考三项只适用于 `deepseek` provider 且**非生图 / 非 TTS** 模型。
- 注册时会校验：`enabled_params` 里**不在目录**（拼写错误 / 手改 TOML）或**与当前模型 scope 不匹配**
  的名字一律记 warning 后忽略，面板把这两类渲染成警告行——「配了却不生效」不允许静默。
- **provider 私有键与生图 payload**：DeepSeek 思考参数在注册时合成 `__deepseek_*__` 私有键，
  生图模型（`model_type = "image"`）一律不注入，避免私有键被无过滤地并入生图请求体。
- ⚠️ **DeepSeek 思考三项的例外（有意保留，勿当 bug）**：这三项在运行时是**由 provider 私有键合成**、
  按配置值**始终生效**，不受 `enabled_params` 门控——只有这样才不会让既有配置
  （尤其是连 `[models.registry.settings]` 段都没有的条目，其思考参数取 schema 默认值）
  在升级后突然丢掉思考模式。它们在 `enabled_params` 里的唯一作用是**面板展示口径与旧配置推断**：
  列进去就出现在「已添加参数」区（可编辑值、可移除），移除不会改变请求体内容。
  真正**严格受 `enabled_params` 门控**的是四个真实请求体参数
  （`frequency_penalty` / `presence_penalty` / `image_api` / `image_reference_param`）。
- 旧配置（没有 `enabled_params`）首次加载时按「值 ≠ 默认值 ⇒ 视为已启用」推断一次并写回配置，
  面板会提示「已按旧配置推断，请复核」。

调用方在 `[models.assignments]` 中只保存 `model_ref`（本机引用名，不发给供应商），因此同一个模型可以被多个调用方复用：

| 调用方字段 | 默认 model_ref | 用途 |
|---|---|---|
| `primary_chat_model` | deepseek-flash | 主对话（Agent 编号 0） |
| `agent_model_1` | deepseek-flash-max | 子 Agent（编号 1，max 推理） |
| `agent_model_2` | deepseek-flash-high | 子 Agent（编号 2，high 推理） |
| `agent_model_3` | deepseek-flash-off | 低成本任务（编号 3，非推理） |
| `vision_model` | deepseek-flash-high | 图像识别（默认复用 deepseek-flash，缺 Key 时降级） |
| `tts_model` | cosyvoice2 | 语音合成（TTS 关闭时不注册） |
| `creator_image_models`（列表） | []（默认空） | 生图（可分配多个 model_ref；需要 AI 绘图时再添加真实可用的生图模型） |

注册时机：配置加载时按模型库条目逐个注册到运行时模型注册表（同 `model_ref` 只注册一次）；`vision_model` / `tts_model` 缺 Key 时只告警并降级，主对话 / Agent 模型缺 Key 会直接报错并列出全部缺失项。

### 改模型后：哪些立即生效、哪些必须重启

在模型库点「保存并重载」会重建这些组件的 provider：**主对话 / 视觉 / 档案总结 / TTS / 生图 /
解题 Agent / 自修复 Agent**。

**表情包图片解析**（`EmojiService.install_vision_provider`）与**技能**
（绘图看参考图、图片解析）也会一起换：技能侧按「谁实现了 `install_vision_provider`
就推给谁」扫描 `SkillManager.all_skills`，以后新增会看图的技能只要实现同一入口就自动跟上。

实现方式是每个组件注册成**独立的热重载消费者**（[runtime/provider_reload.py](../../app/src/neobot_app/runtime/provider_reload.py)），
`models` / `env` 变更时分发；注册表逐个隔离失败，一个组件建不起来不会拖垮其余。

两点仍需注意：

- 别用 `changes.needs_restart_count` 判断「有没有没热更到的部分」：热重载分类表把
  `models` 整体标成可热重载，那个计数**恒为 0**。真正的判断依据是 `needs_restart_parts`
  （由 `MODEL_RELOAD_GAPS` 驱动）—— 该清单经审计后**已清空**，即目前清点到的持有者都能热重载。
  面板在模型库保存 / 删除后会常驻显示这条提示，清单一旦非空就会重新出现。
- 服务注册表里的 `services["vision_provider"]` 仍是**启动期实例**（仓库内无消费者）；
  插件若读取它，换模型后需要自行重新取。

## Agent 模型路由（`agent_model` 配置）

每个 Agent 通过编号（0-3）选择使用的模型：

| 字段 | Agent | 默认编号 |
|---|---|---|
| `main_agent` | 主回复 Agent | 0 |
| `creator` | Creator（生图/表情包） | 1 |
| `memory` | 记忆 Agent | 1 |
| `chat_interaction` | 聊天互动 Agent | 1 |
| `willingness` | 回复意愿 Agent | 1 |
| `scheduled_task` | 定时任务 Agent | 1 |
| `archive_summary` | 档案自动总结 | 1 |
| `self_heal` | 自修复 Agent | 1（强推理，需读日志/定位缺陷） |

## 共享工具与 PTC

主回复、解题与新子 agent 共用 `agent.tools` 任务工具模式，修改配置后重启切换：

- `mode="native"`（默认）：直接使用精简文件、Python／shell、网络、默认 Python LSP、作业和基础任务／交互工具；不暴露 `run_code`、持久终端、goal、subagent、workflow、Ralph 或审计查询。
- `mode="ptc"`：任务工具线上仅暴露 `run_code`，基础与复杂编排叶子只能通过其程序调用，不能直接调用。默认 `ptc_enabled=true` 表示 PTC 能力可用，但仍默认普通模式；关闭该能力时不能选择 PTC。旧 `both` 配置会告警并按精简普通模式加载；建议更新为 `native`。
- 主聊天的聊天、图片、凭据、文件交付业务仍原生可见。仅重复 `sandbox_manager` 文本读写／编辑／glob／grep 别名隐藏且拒绝；目录列表、二进制及收发工具保留。

敏感操作复用管理员凭据，模式切换不扩大继承 ACL 或真人权限，图片复用现有视觉链路。LSP 默认使用正式依赖 pylsp，`lsp_servers={}` 不表示禁用，需使用 `lsp_enabled=false`。完整清单、边界与配置见 [Agent 工具与 PTC](Agent工具与PTC.md)。

## 专职子 Agent

### Problem Solver（解题 Agent，[`app/src/neobot_app/agents/problem_solver.py`](../../app/src/neobot_app/agents/problem_solver.py)）

处理需要深度思考的任务（数学、代码、研究），支持：

- 后台运行 + 完成通知（`notification_retry_seconds`、`max_retries`、`startup_grace_seconds`）
- 结果可保存到沙箱并返回文件路径（`allow_sandbox_output`）
- 每个聊天流最多保留 `max_tasks_per_pipeline`（默认 5）个后台任务
- 超时 `timeout_seconds`（默认 600s）、最大 Token `max_tokens`（默认 20480）、推理强度 `reasoning_effort`（默认 max）
- 共享工具模式使用 canonical 工具和默认网络／Python LSP，不再注册旧 `search/read_page/search_status/write_file/read_file/parse_image` 别名
- `get_chat_context` 与 `submit_solution` 协议保留：普通模式直接调用，PTC 中在 `run_code` 内调用；解题 Agent 的 PTC 线上仅有 `run_code`

### Self-Heal（自修复 Agent，[`app/src/neobot_app/agents/self_heal.py`](../../app/src/neobot_app/agents/self_heal.py)）

通过 loguru ERROR sink 累积异常，触发后自动唤起 Agent 诊断、尝试安全修复并写 debug 报告，通过通知系统向管理员私聊推送。AI 上游异常（网络波动/超时/限流/欠费与余额不足/鉴权失败/上游 4xx·5xx/上游回包解析失败）已降级为 WARNING，不进入 ERROR 采集，避免正常抖动误触发自修复。关键参数：

- 触发阈值：`traceback_threshold`（默认 3 个带 traceback 的异常）或 `rate_threshold`（默认 60 秒内 10 个错误）
- 运行预算：`timeout_seconds` 默认 7200s（2 小时）；工具轮次不设上限（靠总超时兜底），上下文超过约 12 万字符时自动调用 `runtime/compact` 压缩较早消息，避免上下文膨胀导致诊断失败
- 节流：`min_interval_seconds`（默认 300s）、`daily_limit`（默认每日 5 次，防止费用失控）
- 接收人：`admin_account`，留空回退到 `chat.admin_accounts[0]`
- 结果通知会附带异常发生的相对时间（如「最早约 2 小时前，最近一次约 15 分钟前」），时间为发送通知时重新计算的近似值，便于判断报告是否已经过时

## 主 Agent 执行循环

主回复 Agent 在提示词约束下执行工具调用循环（`packages/chat` 中的 Agent 运行时）：

1. 构建提示词：system 承载人设与规则，上下文/聊天记录/当前时间作为独立 user 块追加（见 [提示词系统](./提示词系统.md)）
2. 调用主模型，得到回复文本或工具调用
3. 工具调用经 SkillManager / 插件工具注册表执行并回填结果
4. 循环直至生成最终回复（send_reply）、取消（cancel）或达到 `agent_max_iterations`（默认 200）

关键约束配置（`chat` 段）：

- `agent_wait_max_seconds`：wait 工具单次最大等待（默认 60s）
- `agent_max_iterations`：单轮回复最大工具迭代次数
- `group_agent_silent_timeout_seconds`：群聊回复管线最长静默时间（默认 120s），wait 等待不计入。
  这是**活动间隔**看门狗：模型/工具每次返回都会重置，超时后果是**强杀管线**
- `silent_nudge_*`：**沉默提醒**。测的是「对用户可见的回复缺失」——连续工具调用轮数
  （首次 5 轮、之后每 10 轮）或超过 `silent_nudge_seconds`（默认 45s）仍未调用过回复工具时，
  注入一条 `[silent_nudge]` user 提醒（**不中断**管线，单事件最多 3 次）。
  10 轮快速工具调用（每轮都 <120s）能躲过上面的看门狗，但躲不过 nudge。详见 [提示词系统](./提示词系统.md)

## 委托（delegate）与多轮协作

主 Agent 委托子 Agent 时保持 `session_id` 延续；若子 Agent 返回中间回复（缺少信息、需要确认等），主 Agent 应继续调用 delegate 并携带 `previous_response` 补充上下文，直到任务完成。此行为在提示词的「任务处理要求」中约束。

## 相关配置

`agent` 段（`Agent` 配置）：`creator`（图像创作）、`system`（工作目录）、`memory`（记忆）、`problem_solver`、`browser`、`sandbox`、`skill`、`file_operation`、`self_healing`。详见 [05-配置参考](../05-配置参考.md)。

## 相关代码文件

| 文件 | 说明 | 关键类/函数 |
|---|---|---|
| [agents/problem_solver.py](../../app/src/neobot_app/agents/problem_solver.py) | 解题 Agent：后台解题、完成通知、沙箱输出 | `ProblemSolverAgent`、`ProblemSolverManager`、`build_problem_solver_agent` |
| [agents/self_heal.py](../../app/src/neobot_app/agents/self_heal.py) | 自修复 Agent：异常累积触发、诊断修复、通知管理员 | `SelfHealAgent`、`SelfHealManager`、`build_self_heal_agent` |
| [runtime/notifications.py](../../app/src/neobot_app/runtime/notifications.py) | 后台任务完成通知（绘图/解题等） | `BackgroundNotificationHub` |
| [runtime/archive_memory_summary.py](../../app/src/neobot_app/runtime/archive_memory_summary.py) | 档案自动总结 Agent 的运行时服务 | `ArchiveMemoryAutoSummaryService` |
| [runtime/standby_service.py](../../app/src/neobot_app/runtime/standby_service.py) | 待机服务：整机停掉 bot 运行时只留核心服务，按当前配置软重启运行（`/standby`、`/reboot`、网页面板） | `StandbyService` |
| [skills/agent_delegation.py](../../app/src/neobot_app/skills/agent_delegation.py) | 主 Agent 委托子 Agent 的 delegate 工具 | `AgentDelegationSkill` |
| [providers/base.py](../../packages/chat/src/neobot_chat/providers/base.py) | LLM Provider 抽象与 HTTP 基础实现 | `Provider`、`BaseHTTPProvider` |
| [providers/openai.py](../../packages/chat/src/neobot_chat/providers/openai.py) | OpenAI 兼容 Provider（含 DeepSeek 官方/OpenAI 样式思考模式转换） | `OpenAIProvider` |
| [runtime/agent.py](../../packages/chat/src/neobot_chat/runtime/agent.py) | Agent 主体：工具调用循环（`max_iterations`）、工具执行与流式回调 | `Agent` |
| [graph/graph.py](../../packages/chat/src/neobot_chat/graph/graph.py) | 状态图定义（节点/边/入口），供插件用 `Workflow` 编排自定义流程 | `StateGraph` |
| [graph/executor.py](../../packages/chat/src/neobot_chat/graph/executor.py) | 状态图执行器（按边推进节点，非主回复路径的工具循环） | `CompiledGraph` |
| [graph/nodes.py](../../packages/chat/src/neobot_chat/graph/nodes.py) | 内置图节点（技能注入节点） | `skill_node` |
| [tools/registry.py](../../packages/chat/src/neobot_chat/tools/registry.py) | Agent/工具注册表 | `AgentRegistry` |
| [config/schemas/bot.py](../../app/src/neobot_app/config/schemas/bot.py) | 模型注册表与 Agent 路由的配置定义 | `Models`、`AgentModelRouting`、`ModelRegistration` |
