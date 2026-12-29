---
flow: 00-overview
covers:
  - app/src/neobot_app/cli.py
  - app/src/neobot_app/bootstrap/
  - app/src/neobot_app/runtime/
  - app/src/neobot_app/reply/
  - app/src/neobot_app/message/
  - packages/adapter/src/neobot_adapter/
verified_against: 7038d13
verified_hash: 01edf01aa446
---

# 00 全局视图：进程启动 -> 入站 -> 处理 -> 出站 -> 停机

## 范围

公开 CLI 的程序名固定为 `neobot`，版本号仍从包元数据读取；Python 3.14 下也不依赖 argparse 对解释器启动方式的默认推断。

这是**跨模块的一张总图**：从 `cli.main` 装配进程，到一条 QQ 消息进来、被判定、走回复管线、
把结果发出去，最后遇到停机信号如何有界拆除。单模块细节不在这张图里，分别见：

* 启动装配与停机细分 -> `01-startup-shutdown.md`
* 适配器入站与队列 -> `02-inbound-message.md`
* 回复管线状态机与看门狗 -> `03-reply-pipeline.md`
* Agent 循环与工具迭代 -> `04-agent-loop.md`
* 模型路由与降级计费 -> `05-llm-routing.md`
* 联网搜索三级回退 -> `10-web-search.md`

## 流程

```mermaid
flowchart TD
    A["进程启动 cli:main"] --> AL["run: InstanceLease(DATA_DIR)<br/>装配前取得实例目录租约"]
    AL -- 已被占用 --> AX["拒绝启动第二个实例"]
    AL -- 已取得 --> B["bootstrap:create_application<br/>装配: 配置/存储/适配器/插件/模型路由"]
    B --> LC["本机控制服务 + 发现文件<br/>Bearer / 实例身份 / 随机端口"]
    LC --> Z{装配成功?}
    UI["独立 CLI / Textual"] -. 查看状态或选定插件开发 .-> LC
    Z -. 否 .-> ZS["待机模式 StandbyService<br/>起面板修配置, 不碰 QQ"]
    Z -- 是 --> C["NeoBotApplication.run_forever"]
    C --> C1["start(): 文件服务 -> 插件 -> 适配器<br/>-> 事件入口 -> 后台任务"]
    C1 --> D{启动抛异常?}
    D -- 是 --> D1["_rollback_start 反向释放已启动组件"]
    D -- 否 --> E["反向 WS 监听就绪<br/>等待框架连入"]

    E --> F["反向 WS 收帧<br/>_handle_client"]
    F --> G{帧是 JSON 对象?}
    G -- 否 --> G1["跳过 + 告警<br/>连接与分发循环都存活"]
    G -- 是 --> H["入队 group/friend queue<br/>put_message"]
    H --> I["分发循环 _dispatch_loop"]
    I --> J["事件管道 event_pipeline"]

    J --> K{命中命令?}
    K -- 是 --> K1["CommandService 处理<br/>内置命令 / 面板 / 插件命令"]
    K -- 否 --> L["意愿判定 willing + 冷却 + 概率"]
    L -- 不回复 --> M1["静默丢弃"]
    L -- 回复 --> M["回复管线 Orchestrator"]
    M --> MP{"会话发言策略允许?"}
    MP -- 否 --> M1
    MP -- 是 --> N["Agent 循环 provider.chat"]
    N --> O{有工具调用?}
    O -- 是 --> O1["执行工具; 失败以 tool 消息回灌"]
    O1 --> N
    O -- 否 --> P["后处理 postprocess -> 发送 sender"]
    P --> SP{"适配器发送前再次检查策略"}
    SP -- 允许且发送成功 --> Q["自身发言入队/落盘<br/>供后续上下文重组"]
    SP -- 拒绝 --> SB["SpeechBlocked 停止后续发送<br/>已有回执保留完成与冷却；通知不算完整投递"]

    N -.->|provider 异常| NX["ProviderError 上抛<br/>编排层降级, 不入历史"]
    N -.->|调用联网搜索| S1["web_search 三级回退<br/>HTTP -> 浏览器 -> DDG"]
    LC -.-> PD["当前 PluginRuntime<br/>加载源码 / 选定监听 / 事务重载<br/>锁内复核状态与代际"]
    E -.->|stop / 待机 / 软重启| R["有界拆除: 停止入口 -> 适配器<br/>-> 后台任务 -> 插件"]
    R --> RP{"进程退出或换进程?"}
    RP -- 仅应用代际切换 --> ZS
    RP -- 是 --> RC["进程收尾: 状态服务保留只读<br/>等待插件监测与在途事务完成"]
    RC --> RX["关闭控制服务与发现文件<br/>最后释放实例租约"]
```

## 时序

```mermaid
sequenceDiagram
    autonumber
    participant CLI as cli.main
    participant LC as 本机控制服务
    participant BS as bootstrap
    participant APP as NeoBotApplication
    participant AD as OneBotAdapter
    participant Q as MessageQueue
    participant EP as EventPipeline
    participant OR as ReplyOrchestrator

    CLI->>CLI: InstanceLease.acquire，重复实例在装配前退出
    CLI->>BS: create_application()
    BS-->>CLI: application（装配完成或待机）
    CLI->>LC: 启动本机控制接口并原子写发现文件
    Note over CLI,LC: 独立控制台连接当前 PID，创建插件后只选择该插件的监听
    CLI->>APP: run_forever() -> start()
    APP->>AD: start() 起反向 WS 监听
    Note over APP,AD: 未连上不致命，事件入口照常待命
    AD->>Q: put_message(帧)
    Q->>EP: event_pipeline(消息)
    EP->>OR: 需要回复 -> 回复管线
    OR-->>Q: 发送结果 + 自身发言入队
    CLI->>APP: request_stop() / request_restart()
    APP->>AD: stop() 有界拆除
    opt 进程退出或换进程
        CLI->>LC: begin_shutdown，stopping=true 并拒绝新写入
        CLI->>CLI: 等待插件清理，控制状态与实例租约仍保留
        CLI->>LC: close，移除自己的发现文件
        CLI->>CLI: 释放 InstanceLease 后正常退出或换进程
    end
    Note over CLI,LC: 仅应用代际切换时，控制服务与实例租约继续保留
```

宿主的 `speaking_policy` 服务与适配器 core 共享同一注册器。插件添加的发言限制按交集判断，
空注册器保持原行为；管理命令的临时绕过只作用于自身策略，离开作用域即撤销。
该服务只决定是否发言，不调用睡眠唤醒或待机切换。
一轮中已有消息送达时，后续策略拒绝仍保留回复完成终态；尚未送达时按取消收尾。

## 细节

> 下面每一块都是**默认折叠**的细节图：主链路看不懂时再展开。折叠块用 Markdown 的
> \`<details>\` + \`### 小节\` 写法，GitHub 上同样可折叠，本地查看器会渲染成可点击卡片。

<details>
### 装配顺序：create_application 里谁先谁后

\`\`\`mermaid
flowchart LR
    A["loguru / logger_factory"] --> B["config: _load_config_for_reuse"]
    B --> C["sync_data_files + sync_default_prompts"]
    C --> D["PromptStore / ChatFlowRegistry / SleepService / StandbyService"]
    D --> E{"_REUSE_ENABLED ?"}
    E -- 是 --> F["_reuse_or 复用上一代实例"]
    E -- 否 --> G["全部新建"]
    F --> H["storage: _engine + uow_factory"]
    G --> H
    H --> I["usage / billing / AvatarStore"]
    I --> J["build_message_queues -> group_queue, friend_queue"]
    J --> K["adapter + HotReloadRegistry(AdapterSupervisor)"]
    K --> L["memory / vision_provider / main provider"]
    L --> M["emoji / file_server / 运行时组件 / sandbox"]
    M --> N["commands / skills / 插件宿主<br/>PluginRuntime(watch=config.plugins.watch)"]
    N --> O["ReplyOrchestrator + 各 manager.set_orchestrator"]
    O --> P["build_pipelines_and_app -> NeoBotApplication"]
\`\`\`

顺序就是生效顺序：**存储先于业务**、**适配器先于管线**，因为入站事件一旦开始流动，
下游组件必须已经就绪（\`bootstrap/__init__.py:655 create_application\`）。

Markdown 图片转换器在 `bootstrap/parts/core_services.py` 中接收浏览器组件提供的
`screenshots`，与卡片和浏览器技能共用操作锁。`send_long_reply` 的公式经本地 KaTeX
排版、等待字体后截 PNG；浏览器失败时保留公式源码降级。详见 `13-render-cards.md`。

单美元定界符支持 `$42$`、`$0.33$`、`$2m$` 等短公式；价格分隔、跨行及未转义的百分号仍走文本路径。
维护服务的 `ProviderReloadConsumer` 使用类型检查导入，实际构造时再延迟导入，不改变装配顺序。
浏览器装配先检查显式 `browser_path`：有效时直接复用；不存在或不可访问时告警并清空，
随后自动检测已有浏览器，确实缺失时才安装 Chromium，避免把无效路径继续传入运行实例。
</details>

<details>
### 启动顺序：NeoBotApplication.start 的 13 步

\`\`\`mermaid
flowchart TD
    S1["file_server.start"] --> S2["tts.initialize"]
    S2 --> S3["plugin.load_registered"]
    S3 --> S4["adapter.start 反向 WS 开始监听"]
    S4 --> S5["connection_probe.observe 最多 30s, 永不抛"]
    S5 --> S6["bot_detector.refresh"]
    S6 --> S7["plugin.start_all<br/>启动插件后按 plugins.watch 启动源码监测"]
    S7 --> S8["chat_stream.initialize"]
    S8 --> S9["emoji.start"]
    S9 --> S10["background_coros: sleep ticker / help 预渲染 / 沙箱维护"]
    S10 --> S11["browser_lifecycle.start"]
    S11 --> S12["event_ingress.start 事件入口开通"]
    S12 --> S13["scheduled_task_manager / markdown_image / report 循环"]
    S13 --> OK["_started = True"]
    S0 -.standalone 路径.-> S3
    S1 -.任一步抛异常.-> RB["_rollback_start(started) 反向释放"]
\`\`\`

注意 \`started.append(...)\` 的顺序就是回滚顺序的逆序：回滚只释放**已经成功启动**的组件，
半启动状态不会留在内存里（\`runtime/application.py:138\`）。

`bootstrap/_skills.py:177` 把 `[plugins].watch`（默认 `false`）传入插件运行时；
`start_all` 在插件启动后建立源码指纹基线并启动后台监测。文件扫描在线程执行，
源码变化由现有事务重载处理，不改变消息入口与适配器顺序；详见 `08b-plugin-runtime.md`。
</details>

<details>
### 入站收帧：AdapterCore._handle_client 的两道守卫

\`\`\`mermaid
flowchart TD
    A["websockets.serve 回调 _handle_client"] --> B["加入 active_connections + 置 _connection_established 闩锁"]
    B --> C["async for message in websocket"]
    C --> D{"json.loads 成功?"}
    D -- 否 --> D1["告警 + continue 连接不死"]
    D -- 是 --> E{"isinstance(data, dict)?"}
    E -- 否 --> E1["告警 + continue<br/>数组/字符串帧不再打死分发循环"]
    E -- 是 --> F{"data 里有 echo 字段?"}
    F -- 是 --> G["_fulfill_echo 幂等兑现回执"]
    F -- 否 --> H["_handle_event"]
    H --> I{"第二道 dict 守卫"}
    I -- 否 --> I1["丢弃"]
    I -- 是 --> J["message_queue.put_nowait（满则丢弃并打印）"]
    J --> K["_handle_meta_event 心跳等"]
\`\`\`

闩锁（\`_connection_established\`）与活跃连接集合是**两条独立判据**：
\`wait_for_connection\` 必须两者同时成立，只看闩锁会把「刚断开」误报成「已连接」
（\`packages/adapter/src/neobot_adapter/onebot/receiver/core.py:155\`）。
</details>

<details>
### 事件入口：EventGateway 订阅 -> EventPipeline 分派

\`\`\`mermaid
flowchart TD
    A["adapter._dispatch_loop 取队列"] --> B["EventDispatcher.publish 按 priority 派发"]
    B --> C["EventGateway.handle 组装 EventContext"]
    C --> D["hook_bus.dispatch 插件钩子（异常只记日志）"]
    D --> E{"ctx.consumed ?"}
    E -- 是 --> E1["插件已接管, 到此为止"]
    E -- 否 --> F{"post_type"}
    F -- message --> G["EventPipeline.handle_*_message_event"]
    F -- notice --> H["NoticeHandler.handle 撤回/表情回应/戳一戳"]
    F -- request --> I["OneBotRequestHandler.handle"]
    F -- meta_event --> J["LifecycleHandler.handle 心跳/生命周期"]
    G --> K["去重 -> 工具输入短路 -> 命令 -> 入队 -> 画像 -> 意愿"]
\`\`\`

订阅只有 \`EventGateway.start\` 一处（\`runtime/gateway.py:51\`），
\`EventPipeline\` 不再自订阅 —— 曾经两处都订阅导致同一事件被处理两次（\`event_pipeline.py:130\`）。
</details>

<details>
### 别把「队列」当成分发器

\`\`\`mermaid
flowchart LR
    subgraph 真实结构
      A["OneBotAdapter._dispatch_loop<br/>adapter.py:384"] --> B["MessageQueue<br/>纯数据结构, 按 queue_key 分桶"]
      B --> C["EventPipeline 消费"]
    end
    subgraph 常见误解
      X["以为 queue.py 里有 _dispatch_loop"] -.-> Y["queue.py:115 只有 MessageQueue<br/>没有循环、没有异常保护"]
    end
\`\`\`

\`app/src/neobot_app/message/queue.py\` 只负责容量、权重、时间戳与渲染成文本；
**分发循环在适配器包内**（\`packages/adapter/src/neobot_adapter/onebot/adapter.py:384\`），
异常保护也在那里（单个事件处理失败只记 ERROR 并继续）。
另有一个线程版 \`listener/manager.py\` 的 \`_dispatch_loop\` 是**遗留实现**，已在 fix(24)（2026-10-23）删除，现行适配器不引用。
</details>

<details>
### 停机与软重启：有界拆除

\`\`\`mermaid
flowchart TD
    A["SIGINT/SIGTERM 或面板/命令<br/>(面板退出走核心 process_stop 信号)"] --> B{"是软重启?"}
    B -- 否 --> C["request_stop -> _shutdown_event.set"]
    B -- 是 --> D["request_restart -> 额外置 _restart_requested"]
    C --> E["run_forever 退出 -> stop()"]
    D --> E
    E --> F["_stop_components 逐个 shield 执行"]
    F --> G["self_heal/problem_solver/report 先停"]
    G --> H["event_ingress.stop 关入口"]
    H --> I["reply_orchestrator.shutdown 取消在途回复"]
    I --> J["flush_pending_summaries 落摘要"]
    J --> K["plugin.stop_all：先等源码监测与在途重载结束<br/>再停插件 -> adapter.stop（12s 先报错，再 shield 等）"]
    K --> L["tts / file_server / engine.dispose"]
    L --> M{"restart_requested ?"}
    M -- 是 --> N["cli.cmd_run: os.execv 原地换进程"]
    M -- 否 --> O["进程正常退出"]
\`\`\`

超时只用于**报告**：\`_drain_shutdown_task\` 打印「仍在等待、不会启动新进程」后继续 shield 等，
取消不等于停止（\`cli.py:131\`、\`application.py:535\`）。
两个**核心持有的信号**并列：`process_restart`（换一代运行时）与 `process_stop`（让进程退出，后加）。
面板的 `POST /api/admin/shutdown` 走后者 —— 只接受本机来源并要求管理权限，请求立即返回，
调用方须按进程存活轮询。`cli.py` 的 `stop_watcher` 收到后调用的仍是 `request_stop()`，
**与 SIGINT/SIGTERM 同一个汇点**，所以上面这条停机顺序不受入口影响。

独立 CLI / Textual 的 `/v1/stop` 同样投递现有 `request_stop()`。`run()` 在装配前取得
数据目录租约；进程收尾先把本机控制服务切成只读并等完在途写入，核心插件清理完成后
才关闭服务、清理发现文件并释放租约。关闭控制台本身不会停止机器人。
</details>

## 关键状态

凭据入口只在当前会话有待签发或可用凭据时尝试匹配；无目标时直接进入普通消息管线。
冷却提示仅发送给具备签发权限、提交了码格式文本的用户，且每轮冷却只提示一次；其余未命中消息继续正常处理。

| 状态 | 谁置位 | 谁清理 | 失败时停在哪 |
|---|---|---|---|
| 实例租约与本机控制状态 | `cli.run` 装配前取租约；核心插件就绪前启动控制服务 | 核心清理结束后关闭服务与发现文件，最后释放租约 | 第二进程拒绝装配；停机中保留 `stopping=true` 只读状态 |
| 应用已启动 `_started` | `NeoBotApplication.start()` | `stop()` / `dispose()` | 启动异常 -> `_rollback_start` 反向释放，`_started=False` |
| 关闭事件 `_shutdown_event` | `request_stop()` / `request_restart()` | `start()`（非重启时 clear） | 超时只打印报告，绝不提前 exec 新进程 |
| 待机模式 `StandbyService` | 配置缺失 `_CONFIG_ERROR` 或面板按钮 | 面板/命令恢复运行 | 待机时只留面板与命令，运行时不启动 |
| 适配器连接 | 收到首个框架连接 | 停止/重建/线程收尾 | 探针只观察不致命，面板与管线照常启动 |
| 回复管线状态机 | 事件管道 | 发送完成/取消/失败 | 终态 COMPLETED / FAILED / CANCELLED 无出边 |

## 易错点

QQ 官方通道的 `file_info` 只表明图片已上传。最终投递由 `MessageSender` 提交图片消息，
按发送回执决定是否记录成功。详见 [表情包计次](14-emoji-image-parse.md) 和 [绘图交付](15-drawing.md)。

* **入站帧必须先判 `dict`**：数组/字符串帧若直接入队会打死分发循环（见 `fix(13)`）；
  连接存活与分发循环存活是两条独立判据，别只看其中一条。
* **配置 diff 看不见 `.env`**：环境变量由 `load_env()` 直接写 `os.environ`，不进
  `BotConfig` 快照，所以「只改环境变量」时 `changed_paths` 是空的 —— 热重载消费者不被触发、
  新凭据不生效，而提示还会说「没有检测到配置项变化」。面板保存 env 时会显式声明
  `env` 路径把它补上（issue #74）。
* **热重载的覆盖面 = 注册的消费者数**：只有声明关心 `models` / `env` 的消费者会被通知。
  装配期共注册 7 个：`provider`（主对话 / 视觉 / 档案总结，共享 bundle 原子换装）、
  `tts`、`creator_image`、`emoji`、`skills`、`problem_solver`、`self_heal` —— 各自独立，
  注册表逐个隔离失败，所以一个组件建不起来不会拖垮其余。
  **构造期固化了模型产物的组件必须注册 `ModelConsumerReload`**
  （`runtime/provider_reload.py`），否则改配置后它只会静默用旧值 ——
  TTS 以前正是如此：模型没注册就干脆不建服务，补完平台 Key 也必须重启进程。
  两个可选 Agent 的 provider 被闭包捕获，只能**重跑装配**来换；装配被跳过
  （provider 不可用）时要显式 `set_agent(None)`，否则旧 Agent 会继续持旧凭据跑。
  `emoji` 换装 `EmojiService.install_vision_provider`；`skills` 按
  「谁实现了 `install_vision_provider` 就推给谁」**扫描** `skill_manager.all_skills`
  （它是 **property 不是方法**），新增会看图的技能自动跟上。
* **分类表说「可热重载」不等于覆盖全了**：`models` / `env` 被整体标成可热重载，
  于是 `needs_restart_count` 恒为 0，面板会说「0 项需重启」—— 而启动期把 `vision_provider`
  交给了一大批组件（emoji / drawing / application / skills / sender 等），它们仍在用旧 provider。
  缺口清单显式写在 `runtime/provider_reload.MODEL_RELOAD_GAPS`，**补一个删一条**；
  面板文案由 `_append_model_reload_hint` 追加「仍需重启」提示（issue #75）。
  重建器取 provider 必须**现取**（`_current_vision_provider`），把装配闭包里的启动期实例
  再注入一遍 = 换了但没换，比不重建更隐蔽。
* **适配器没连上不代表启动失败**：`start()` 里连接探针只观察不致命，启动流程与面板不因
  「框架还没连上」被回滚。
* **provider 异常不再降级成 assistant 文本**：历史里不能出现 `Error: ...`
  （见 `fix(12) §4.2`），失败要在编排层显式处理。
* **自身发言必须入队**：否则管线重组后丢失，表现为重复回复（见 `fix(2)`）。
* **停机超时是报告，不是许可**：`_drain_shutdown_task` 超时只提示，不会提前启动新进程。
* **控制台与宿主不是两个实例**：开发命令经本机控制接口调用现有 `PluginRuntime`；
  停止请求已接收也不表示退出完成，要等控制状态、发现文件与实例租约完成收尾。
* 本图只画主链路；搜索回退、记忆摘要、插件热重载等分支各自有专图，改动时请落到对应文件。
