---
flow: 03-reply-pipeline
covers:
  - app/src/neobot_app/reply/orchestrator.py
  - app/src/neobot_app/reply/orchestrator_parts/
  - app/src/neobot_app/reply/event.py
  - app/src/neobot_app/reply/sender.py
  - app/src/neobot_app/reply/postprocess.py
  - app/src/neobot_app/reply/output_guard.py
  - app/src/neobot_app/reply/vision_context.py
  - app/src/neobot_app/reply/flow_registry.py
verified_against: 8bab1125
verified_hash: c2818d3df961
---

# 03 回复管线：状态机 / 冷却 / 静默看门狗 / 发送与后处理

## 范围

从事件管道喊 `start_reply` 到消息真正发出去（并把自身发言写回队列）的全部环节：
状态机、同会话去重、冷却、两种模式（common / agent）、静默看门狗、后处理与输出兜底、发送。
意愿判定本身见 `02-inbound-message.md` 的细节块与 `willing` 小节；工具迭代见 `04-agent-loop.md`。

## 流程

```mermaid
flowchart TD
    A["事件管道 _start_reply_with_tracking"] --> B["orchestrator.start_reply"]
    B --> C{"_closed?"}
    C -- 是 --> C1["拒绝：管线已关闭"]
    C -- 否 --> D["_resolve_mode: common / agent"]
    D --> E{"同会话已有在跑管线?"}
    E -- 是 --> E1["skipped_pipeline_overlap 直接返回"]
    E -- 否 --> F{"距上次回复 < reply_cooldown_seconds?"}
    F -- 是 --> F1["skipped_cooldown 返回 None<br/>（skip_cooldown=True 可绕）"]
    F -- 否 --> G["create_task(_run)"]
    G --> H["PENDING -> BUILDING_PROMPT"]
    H --> I{"reply.decide.before/after 被消费?"}
    I -- 是 --> I1["CANCELLED + 发 reply.cancel"]
    I -- 否 --> J{"mode"}
    J -- common --> K["_run_common_mode"]
    J -- agent --> L["_run_agent_mode + 静默看门狗"]
    K --> M["GENERATING -> _generate_reply"]
    L --> M
    M --> N["SENDING -> _send_reply"]
    N --> O["后处理 + 输出兜底 + 逐句发送"]
    O --> P["每条投递即记回执与冷却<br/>本轮按实际投递补 COMPLETED"]
    P --> Q["on_reply_done: 处理回复期间积压的消息"]
    N -.取消.-> R["无回执 CANCELLED<br/>已有回执保留 COMPLETED"]
    N -.异常.-> S["无回执 FAILED + _handle_runtime_failure<br/>已有回执保留 COMPLETED"]
```

## 时序

```mermaid
sequenceDiagram
    autonumber
    participant EP as EventPipeline
    participant OR as ReplyOrchestrator
    participant AG as Agent/provider
    participant PP as postprocess
    participant SD as ReplySender
    participant Q as MessageQueue

    EP->>OR: start_reply(event, queue, queue_key)
    OR->>OR: 去重 / 冷却 / 建任务
    OR->>AG: _build_prompt + 生成
    AG-->>OR: 文本或工具调用
    OR->>SD: send_reply(text)
    SD->>PP: process_reply_text 切句
    PP-->>SD: segments + fallback_used
    SD->>Q: 逐句发送，适配器逐条检查发言策略
    SD->>OR: 每条成功即保留回执、更新冷却和回复位置
    SD->>Q: _emit_self_sent 自身发言入队 + 落盘
    OR->>OR: 按实际投递补 COMPLETED
```

## 细节

<details>
### 状态机：七个状态与合法迁移

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> BUILDING_PROMPT
    BUILDING_PROMPT --> GENERATING
    GENERATING --> SENDING
    SENDING --> GENERATING
    SENDING --> COMPLETED
    PENDING --> CANCELLED
    BUILDING_PROMPT --> CANCELLED
    GENERATING --> CANCELLED
    SENDING --> CANCELLED
    PENDING --> FAILED
    BUILDING_PROMPT --> FAILED
    GENERATING --> FAILED
    SENDING --> FAILED
    COMPLETED --> [*]
    CANCELLED --> [*]
    FAILED --> [*]
```

`reply/event.py:19 ReplyState`、`:29 _VALID_TRANSITIONS`；`:58 transition` 对非法迁移直接
`raise RuntimeError`（「非法状态转换: A -> B」），三个终态没有出边。
群聊有个特例：`sender.py:167 _leave_sending` 允许 COMPLETED 之后再次进入 SENDING，
这样模型连续多次 `send_reply` 不会被状态机吞掉；私聊则回到 GENERATING。
</details>

<details>
### start_reply 的四道拒绝（顺序不能换）

```mermaid
flowchart TD
    A["start_reply"] --> B{"_closed?"}
    B -- 是 --> B1["拒绝: 已关闭"]
    B -- 否 --> C["_resolve_mode 先定 common/agent"]
    C --> D{"pipeline_key 已有在跑?"}
    D -- 是 --> D1["skipped_pipeline_overlap:<br/>同会话并发回复会串轮次"]
    D -- 否 --> E{"冷却窗口内?"}
    E -- 是 --> E1["skipped_cooldown 返回 None"]
    E -- 否 --> F["建 ReplyEvent + create_task(_run)"]
    F --> G["_cleanup: 释放 executor / finish_turn / on_reply_done"]
```

`pipeline_key = f"{conversation_ref.kind}:{queue_key}"`（`orchestrator.py:600`）；
冷却基准在每条消息真实投递后由 `_record_reply_delivered` 更新，同时推进已回复位置；
后续分句被拒绝、超时或取消不会撤销已发生的投递。后台通知走 `start_background_reply`，
带 `skip_cooldown=True` 绕过入口冷却；实际发送仍更新该会话的冷却基准。
</details>

<details>
### common 模式：提示词 -> 生成 -> 发送

```mermaid
flowchart TD
    A["_run_common_mode"] --> B["表情包随机触发（按概率决定是否带图）"]
    B --> C["_build_role_messages 组装角色消息"]
    C --> D["_build_prompt + _record_flow_prompt 登记聊天流"]
    D --> E["_apply_pre_reply_hooks 插件可短路"]
    E --> F{"被短路?"}
    F -- 是 --> F1["直接返回，不调模型"]
    F -- 否 --> G["_generate_reply 调 provider"]
    G --> H["_send_reply(self_sent=...)"]
    H --> I["sender.send_reply -> 后处理 -> 发送"]
```

AI 回复检查分流（`:3014`）：`full_check` 直接查；否则先用
`process_reply_text(...).fallback_used` 预演判断是否「需要复核」，需要则追加一条 user 消息
等模型再次 `send_reply`。这样避免「超长必炸」还要多花一次调用。
</details>

<details>
### agent 模式：静默看门狗（内联闭包，不是独立任务）

```mermaid
flowchart TD
    A["_run_agent_mode"] --> B["silent_timeout = group_agent_silent_timeout_seconds<br/>默认 120s"]
    B --> C["silent_deadline = now + timeout"]
    C --> D["reset_silent_deadline(extra) 由活动点调用"]
    D --> E["工具/模型活动:<br/>SILENT_HEARTBEAT ContextVar 下发"]
    E --> F{"一轮结束, silent_remaining() 内?"}
    F -- 是 --> G["继续下一轮"]
    F -- 否 --> H["cancel_for_silence(phase)"]
    H --> I["error=『群聊 agent 管线静默超过 N 秒, 已强制关闭（阶段: x）』"]
    I --> J["非终态 -> CANCELLED, 记 group_agent_silent_timeout"]
    G --> K{"模型调 send_reply?"}
    K -- 是 --> L["send_reply_handler; 返回 False 提示重生成"]
    K -- 否 --> M{"iterations 用尽?"}
    M -- 是 --> N["按失败语义结束"]
```

看门狗是 `_run_agent_mode` 里的闭包 + `SILENT_HEARTBEAT` ContextVar（`orchestrator.py:2031-2095`），
**没有独立任务** —— 调试时不要去找 `watchdog_task` 之类的东西。
</details>

<details>
### 后处理：去壳 -> 控 token 判定 -> 切句 -> 兜底

```mermaid
flowchart TD
    A["process_reply_text(text, bot_name, fallback_template, max_length, max_sentence_count)"] --> B["去标注壳（角色前缀/think 标记）"]
    B --> C["保护颜文字, 避免被切句切碎"]
    C --> D{"控制 token 处理后为空?"}
    D -- 是 --> D1["走 fallback 模板 + fallback_used=True"]
    D -- 否 --> E{"超长?"}
    E -- 是 --> E1["fallback + build_over_limit_guidance"]
    E -- 否 --> F["split_into_sentences_w_remove_punctuation<br/>_stable_seed 保证同文本同切分"]
    F --> G{"句数超限?"}
    G -- 是 --> G1["fallback"]
    G -- 否 --> H["返回 ReplyPostProcessResult"]
    H --> I["ReplySplitPreview.matches 判定『可信切分』"]
```

`postprocess.py:50` 是唯一入口；`:36 ReplySplitPreview.matches` 只有 text 与 segments
**逐字一致**才认为可信，不可信时发送侧不会抑制控制 token。
</details>

<details>
### 输出兜底与发送：两次清洗 + 自身发言入队

```mermaid
flowchart TD
    A["sender.send_reply"] --> B["reply.postprocess.before 钩子"]
    B --> C["_sanitize_outgoing 第一次清洗"]
    C --> D["reply.send.before 钩子（插件可改写）"]
    D --> E["再清洗一次（改写后必须重清）"]
    E --> F{"清洗后为空?"}
    F -- 是 --> F1["丢弃 + warning, 返回 False"]
    F -- 否 --> G["_build_reply_messages"]
    G --> H["reply.postprocess.after 钩子"]
    H --> I["clean_segments（trusted_split 才关控制 token 抑制）"]
    I --> J["逐条发送: 句子冷却 -> send_with_timeout"]
    J --> K["成功即保留回执并调用 on_delivered<br/>再 _emit_self_sent_text 入队 + 快照"]
    K --> L["_schedule_self_sent_persist 后台落盘（永不抛）"]
```

自身发言的合成 message_id 是**严格递减的负数**（`sender.py:561`），与后端真实 id 天然不撞号；
落盘 `event_id` 是 `self:<id>`，软重启后据此补齐 assistant 块。
入队失败只 warning：「宁可少一条上下文，也不能让回复发不出去」。
</details>

<details>
### 超时封装与聊天流登记（失败都不影响回复）

```mermaid
flowchart LR
    subgraph 出站 IO
      A["_send_with_timeout"] --> SG{"适配器 core 发言策略允许?"}
      SG -- 是 --> B["adapter 发送"]
      SG -- 否 --> SX["SpeechBlocked：未投递，不记成功"]
      C["_call_api_with_timeout"] --> D["OneBot API"]
    end
    subgraph 只读登记
      E["record_prompt"] --> F["ChatFlowRegistry"]
      G["record_request"] --> F
      H["set_active"] --> F
      F --> I["面板『聊天流』页只读展示"]
    end
    F -.登记失败.-> J["try/except 降级: 不影响本次回复"]
```

三处登记（`orchestrator.py:1337 / 1357 / 1382`）全部 try/except；
面板按 `pipeline_key` 取快照与后台任务（`flow_registry.py:147`）。
视觉上下文 `ReplyVisionContext`：每轮 `refresh_defaults` 在预算内**并发**加载图片（最坏只等
一次超时，单张 15 秒），`request_messages` 在请求边界追加图片附录，加载失败**可见可重试**；
已判定「拉不到」的图由进程内登记表直接短路，不再每轮重试（见 `14`）。
被 @ 触发的那一轮还会在上下文块末尾追加一条 `[at_mention_wait]` 等待指引（见 `24`）。
</details>

## 关键状态

发言策略的拒绝通过 `SpeechBlocked` 结束本轮，`ReplyEvent.speech_blocked` 保留类型化原因，
避免上层把它当作一般工具错误重试。需要确认投递的定时通知通过
`wait_reply_delivery(event)` 等待本轮已有任务，等待上限沿用提示词、模型和 I/O 阶段的超时总和；
到期取消本轮，阻止超时后迟发。任务已清理时直接读取事件的拒绝原因和发送回执。
若拒绝前已有消息送达，回复事件仍为 `COMPLETED` 并发出 `reply.complete`，后续输出停止；
`speech_blocked` 继续保留，定时通知的部分投递不会被当作全部成功，也不排队补发。
`send_incomplete` 在每次发送开始时置位，全部发送结束才清除；回执逐条保留，通知确认还要求
`send_incomplete=False`。等待超时会取消本轮，部分投递仍完成收尾但不消费通知；
已完整发送、仅后处理钩子尚未返回的回复可以确认。长回复的说明文字和图片分别即时记账。
纯图片与 Markdown 图在最后一条实际发送成功时清除未完成标记，不等待图库登记；
总等待超时仍优先传播已记录的策略拒绝，取消收尾不重复分派已经开始的 `reply.complete`。

| 状态 | 谁置位 | 谁清理 | 失败时停在哪 |
|---|---|---|---|
| `ReplyState` 七态 | `ReplyEvent.transition` | 终态无出边 | 非法迁移直接 RuntimeError；终态补 `completed_at` |
| 同会话在跑标记 `_replying_queues` | `_start_reply_with_tracking` 成功后 | `on_reply_done` | start_reply 返回 None 时不置位（否则会话会被永久锁住） |
| 冷却基准 `_last_reply_time` | 每条实际投递后的 `_record_reply_delivered` | 不清理（只被新值覆盖） | 后续取消/失败不撤销已发部分的基准 |
| `send_response` / `send_incomplete` | 每条真实投递保留回执；发送开始置位未完成 | 全部发送结束清除未完成标记 | 部分投递可完成收尾，但不能确认通知完整送达 |
| 静默看门狗 `silent_deadline` | `_run_agent_mode` 建闭包 | 每轮 `reset_silent_deadline` | 超时 -> CANCELLED + 记 phase，不抛异常上浮 |
| 发送中标记 | `sender._enter_sending` | `_leave_sending` | 群聊允许 COMPLETED -> SENDING 再入 |
| 自身发言落盘任务 | `_emit_self_sent` | 后台任务自行结束 | 永不抛异常，失败只记日志 |

## 易错点

* **冷却不是意愿的事**：`willing/service.py` 里没有 cooldown；回复冷却在
  `orchestrator.py:619`，逐句打字冷却在 `sender.py:456`，静默超时在 `orchestrator.py:2041`。
  改「不回复」的直觉时先确认是哪一层。
* **编排器固化的东西都要能换装**：`install_provider` 与 `install_tts_service` 是同一模式 ——
  只换引用、不关旧对象（由调用方在确认替换成功后统一清理）。编排器在构造时把
  provider 与 TTS 服务都固化下来，而两者都持有模型条目（模型名 / 平台密钥 / 音色），
  所以**改配置后必须重建才能生效**；新增任何「构造期固化的模型产物」时，
  一并提供 `install_*` 并注册成热重载消费者，否则它只会静默用旧值
  （TTS 以前就是：模型没注册就干脆不建服务，于是补完 Key 也必须重启进程）。
* **同会话去重与冷却都会让 `start_reply` 返回 None**：调用方（事件管道）必须把 None 当作
  「本次不回复」，而不是错误 —— 命令同步回复被拒时**不能**丢弃回复中标记。
* **插件改写后必须重新清洗**：`reply.send.before` 之后还有一次 `_sanitize_outgoing`，
  去掉它会让插件注入的标注壳直接发给用户。
* **状态机终态无出边**：想「失败后再发一条」要新建 ReplyEvent，不能把 FAILED 改回 SENDING。
* **回复失败按异常来源分级**：模型上游异常（网络波动/超时/限流/欠费/上游 4xx·5xx/空输出）记
  WARNING，不进自修复 ERROR 采集；本地缺陷（未配置 provider、内部状态异常等）仍记 ERROR
  （`utils/ai_upstream.py`，`modes.py` 两个 `reply.failed` 出口）。
* **自身发言必须入队且允许失败**：入队/落盘失败只 warning（`fix(2)` 的教训是「不入队会丢上下文」，
  但绝不能因为落盘失败把已发出的回复判为失败）。
* **看门狗是闭包不是任务**：关机路径不会去 cancel 它，靠 deadline 自愈；改 `_run_agent_mode`
  时要保证每个可能长时间阻塞的 await 前后都有 `reset_silent_deadline`。
* **空格是中英之间的排版，不是句子边界**：分句器的分隔符集合含半角空格
  （`postprocess.py:197`），而 agent 习惯在英文词前后加空格 —— `这是一个 bot 框架`
  曾被从「个|空格|bot」切成两条。现在**只要空格有一侧是 CJK 就不切**，
  并且一侧 CJK、另一侧字母数字的空格按排版删掉（`_normalize_cjk_latin_spaces`）。
  边界要留神：英文靠「句号/感叹号之后那个空格」断句（半角 `.` `!` `?` 不在分隔符集合里），
  所以**不能**把所有空格都设成不可切，否则 `Hello. World. Bye.` 再也不分句。
* **反引号包住的命令不参与分句**：`split_into_sentences_w_remove_punctuation` 在分句前
  把行内 `` `...` `` 换成占位符，整段不切分、空格不丢，还原时再去掉两侧反引号；
  引用型内容（`` `cancel` ``、`` `*(note)*` ``）保留反引号，否则会变成裸控制词/注记被兜底丢弃。
  是否保留反引号不能只看「注记清洗后为空」—— 清洗会把 `[ -f config.toml ]`、
  `(cd /tmp && make)` 这类方括号/圆括号命令整段当注记清空。判据是「控制词，或清空后
  仍含 CJK / `*` `_` `~` 记号」。占位符编号跳过正文里已有的 U+E000/U+E001；
  保护之后残留的裸反引号（未闭合、跨行、单行三反引号）会清掉；行首（允许缩进，
  列表里的代码块也是合法 Markdown）三个以上是围栏，原样保留。
