# 技能系统（Skills）

Skill 是 NeoBot 给 LLM 扩展能力的核心机制：每个 Skill 以 OpenAI function-calling 格式暴露一组工具，模型在对话中按需调用。工具名自动加 `{skill_name}__` 前缀（如 `browser__navigate`），避免命名冲突。

## 工作机制

- **注册**：[`app/src/neobot_app/skills/base.py`](../../app/src/neobot_app/skills/base.py) 的 `SkillManager` 负责注册、聚合与路由；[`skills/__init__.py`](../../app/src/neobot_app/skills/__init__.py) 的 `build_all_skills()` 在启动时注册全部内置 Skill（支持 `agent.skill.disabled_skills` 黑名单）。
- **协议**：每个 Skill 继承 `SkillModule`，实现 `name`、`description`、`get_tools()`、`execute()`；可选 `instructions`（注入系统提示词的说明）、`session_tools`（Session 模式工具：提交后立即返回，后台执行完成后通知）、`reset()`（跨会话状态复位）。
- **注入**：Skill 工具定义随提示词注入主 Agent（[`packages/chat/skills/inject.py`](../../packages/chat/src/neobot_chat/skills/inject.py)），模型调用时经 SkillManager 分发到对应 Skill 的 `execute()`。
- **会话模式**：耗时工具（绘图等）以 Session 模式运行，模型提交后立即返回，完成后通过通知系统告知。

## 工具定义按需加载

Skill 的工具定义（JSON Schema）会随每一次模型调用一起发送。全部常驻时，实测单次调用的工具
schema 在两万 token 以上，且与对话内容无关——属于纯固定开销。

因此默认只常驻「主回复管线几乎每轮都会用到」的技能工具：

```python
# app/src/neobot_app/skills/__init__.py
DEFAULT_EAGER_TOOL_SKILLS = {
    "chat_history", "drawing", "gallery",
    "image_context", "image_pool", "image_send",
}
```

其余技能的工具定义**不注入提示词**，只保留 `get_instructions()` 生成的一行摘要索引。
模型需要某个技能时先调用 `skills__load_tools`（一次可加载多个），加载后该技能的工具
立即出现在下一轮模型调用里，本轮回合内即可直接使用：

```text
skills__load_tools(skills=["archive_crud", "browser"])
→ 已加载技能工具（本轮即可直接调用）：
    - archive_crud: archive_crud__read_archive, archive_crud__patch_archive, ...
```

### 工具包（把一个大技能拆成多个按需包）

`agent_tools` 的 20 个叶子工具（read/write/edit/run_python/web_search/…）曾经常驻提示词，
实测 8.9K 字符 / 每次模型调用，而生产 18 小时内只被调用过 2 次。现在它拆成 5 个按需包，
**共享同一个工具名前缀 `agent_tools`**，因此加载前后工具名完全一致（`agent_tools__read` 等）：

| 包名 | 覆盖的叶子工具 |
|---|---|
| `agent_tools_files` | read / write / edit / glob / grep |
| `agent_tools_exec` | run_python / pwsh / bash / job_list / job_output / job_kill |
| `agent_tools_web` | web_search / web_fetch |
| `agent_tools_plan` | todo_write / ask_user_question / question_status / enter_plan_mode / exit_plan_mode |
| `agent_tools_misc` | lsp / read_image / skill |

实现要点：`SkillModule.tool_prefix` 允许一个技能群共用前缀，`SkillManager` 改为按**最终工具名**
精确路由（前缀不再与技能名一一对应）；`SkillModule.exposed_to_main_agent=False` 的技能
（如 `agent_tools` 本体）既非常驻也不出现在 `skills__load_tools` 候选里，只作为共享运行时
与执行入口，供解题/子 Agent 与按需包复用。

按需加载状态由 [`skills/activation.py`](../../app/src/neobot_app/skills/activation.py) 的
`SkillToolActivation` 承载，主回复管线（`ReplyToolExecutor`）与独立 Agent 共用同一实现：

- `SkillManager.get_tools(activated, resident=...)` 的 `resident` 可为单个 Agent 覆盖常驻名单
  （沙箱维护 Agent 只常驻维护相关技能，见 `skills/agent_toolset.py` 的
  `SkillToolsetExecutor` + `LiveToolset`：后者每轮从执行器重算工具集，加载后立即生效）；

要点：

- 加载状态属于**当前回复管线**（`ReplyToolExecutor` 实例），管线结束时自然失效，
  不会跨会话泄漏；
- `allowed-tools` 白名单技能限制仍然生效：白名单外的技能即使被加载也不可用；
- 独立 Agent（沙箱维护等）不经过按需加载，用 `SkillManager.get_all_tools()` 一次取全量；
- 可用 `SkillManager(eager_tool_skills=...)` / `build_all_skills(eager_tool_skills=...)`
  覆盖常驻名单；传 `None` 表示保持「全部常驻」的历史行为。

## 内置技能清单（30+）

### 记忆与画像
| Skill | 能力 |
|---|---|
| `archive_crud` | 档案增删改查（user/group/item 档案） |
| `archive`（archive_skill） | 文件压缩与解压（zip/tar） |
| `user_profile` | 用户画像查询/更新（含头像分析） |
| `favorability` | 好感度查询 |
| `adaptive_prompt` | 自适应提示词读写（Agent 永久记忆） |
| `chat_history` | 聊天历史读取 |

### 社交与管理
| Skill | 能力 |
|---|---|
| `group_management` | 群管理（加群/退群/成员管理等） |
| `friend_management` | 好友管理 |
| `forward_message` | 消息转发 |
| `cross_chat` | 跨会话消息传递（来源/档案说明 + 目标流自动加载工具） |
| `gift` | 送礼互动 |
| `birthday` | 生日提醒 |

### 跨聊天通信（cross_chat）

`cross_chat_send` 的 `task` 是「交给目标聊天主 agent 的任务」，**不会**作为消息直接发进目标聊天；
目标管线空闲时直接启动它，正忙时由通知中枢排队注入。

- **来源说明**：投递到 QQ 群/私聊的内容会带 `[跨聊天任务]` 头，写明「这是来自「QQ群 123」的消息」、
  源聊天流档案摘要（`group_summary`/`group_profile` 或 `user_summary`/`user_profile`，最多 400 字）、
  「当前聊天流的其他用户看不到这条消息」以及 `cross_chat_query` 的查看提示；正文在最后。
- **结果回传**：`notification_mode=response` 时回传内容带 `[跨聊天回复]` 头，同样写明来源聊天流与档案。
- **完整档案可读**：摘要只带 400 字；投递头里会给出具体表名与 key，目标 agent 可用
  `archive_crud__read_archive(table_name="group_profile", key="111")` 分页读取源聊天流完整档案。
- **工具自动加载**：聊天流收到过跨聊天投递（队列里有 `source=cross_chat` 的通知，或本轮由跨聊天投递触发）
  时，主回复管线会自动预加载 `cross_chat` 与 `archive_crud` 工具，agent 可直接查来源聊天流、读完整档案，
  无需先 `skills__load_tools`。
- **B站通道例外**：B站侧没有常驻主 agent，任务由通道改写成一次 B站发言，`task` 原文不额外加 QQ 内部说明。
- **交互记录**：每次投递都会写一条 `cross_chat_sessions` 记录（发起方聊天流、目标聊天流、task_id、
  模式、状态、回传正文），`cross_chat_sessions` 工具按当前聊天流查询。记录带本进程的 `boot_id`，
  **重启后旧记录不再显示**（数据仍在库中，等待清理策略）；写入失败只告警，不影响投递与回传。

### 图像与创作
| Skill | 能力 |
|---|---|
| `drawing` | 绘图（生图，后台任务） |
| `gallery` | 图库管理 |
| `emoji_management` | 表情包管理（增删/列表） |
| `sticker` | 贴纸/表情发送 |
| `image_send` | 图片发送 |
| `image_pool` | 图片池管理 |
| `image_parse` | 图片解析（视觉识别） |

### 浏览器与网络
| Skill | 能力 |
|---|---|
| `browser` | 浏览器操作（导航/点击/输入/截图等） |
| `browser_network` | 网络请求拦截与读取 |
| `browser_video` | 视频获取 |

### 任务与文件
| Skill | 能力 |
|---|---|
| `reminder` | 提醒（定时） |
| `background_trigger` | 后台触发 |
| `file_storage` | 文件存储（沙箱内读写） |
| `sandbox_manager` | 沙箱管理 |
| `sandbox_maintenance` | 沙箱持久化维护 |
| `deepseek_balance` | DeepSeek 余额查询（仅在余额检查启用时注册） |
| `balance_query` | 按各模型 `balance_query_hint` 查询供应商余额（配套按需读取的 `balance-query` 技能）；仅在存在含 URL 的 hint 时注册，工具只能请求这些主机 |
| `agents`（agent_delegation） | 子 Agent 委托 |
| `willingness` | 回复意愿设置 |

> 以上清单随版本演进，最新列表以 [`app/src/neobot_app/skills/__init__.py`](../../app/src/neobot_app/skills/__init__.py) 为准。

## 开发自定义 Skill

1. 创建 `SkillModule` 子类，实现 4 个核心方法
2. 在 [`skills/__init__.py`](../../app/src/neobot_app/skills/__init__.py) 的 `build_all_skills()` 中注册（或通过插件系统注册）
3. 通过 `agent.skill.disabled_skills` 可黑名单禁用

示例见 `packages/modloader/example_plugins/` 与 Skill 测试 `app/tests/modules/skills/`。

## 相关配置

- `agent.skill.disabled_skills`：禁用的 skill 名称列表（黑名单），空列表表示全部启用
- `models.registry[].balance_query_hint`：各模型的余额查询方式（地址/方法/鉴权/返回字段）。只有至少一个模型配置了含可解析 URL 的提示时才会注册 `balance_query` 并生成 `balance-query` Markdown 技能；工具只允许请求提示中出现的主机（按主机名匹配），未配置或解析不出 URL 时会移除已生成的技能文档；配置重载会同步刷新工具注册与主机白名单
- `agent.file_operation.enabled`：是否启用文件操作 Agent

## 相关代码文件

| 文件 | 说明 | 关键类/函数 |
|---|---|---|
| [skills/base.py](../../app/src/neobot_app/skills/base.py) | Skill 核心：SkillModule 协议与 SkillManager | `SkillModule`、`SkillManager`、`SkillExecutionToken` |
| [skills/__init__.py](../../app/src/neobot_app/skills/__init__.py) | 全部内置 Skill 的注册工厂 | `build_all_skills` |
| [chat/skills/inject.py](../../packages/chat/src/neobot_chat/skills/inject.py) | 将 Skill 工具定义注入 Agent 状态/提示词 | `inject_skills`、`build_skill_preprocessor` |
| [chat/skills/registry.py](../../packages/chat/src/neobot_chat/skills/registry.py) | 插件 Markdown Skill 的注册表 | `Skill`、`SkillRegistry` |
| [config/schemas/bot.py](../../app/src/neobot_app/config/schemas/bot.py) | Skill 全局配置（禁用列表） | `AgentSkill` |

> 各内置 Skill 的实现文件见 [技能清单](#内置技能清单30) 对应的 `skills/*.py`（如 [drawing_skill.py](../../app/src/neobot_app/skills/drawing_skill.py)、[browser_skill.py](../../app/src/neobot_app/skills/browser_skill.py)）。
