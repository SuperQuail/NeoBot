"""管线层缓存命中率仿真的共享设施：替身、工厂与模拟工具。

这是 ``test_cache_hit_pipeline_simulation.py`` 的测试支持模块（不以 ``test_`` 开头，
不会被 pytest 收集）。观测（请求序列 → 前缀命中率）、脚本化假 provider 与事件驱动
见 ``cache_pipeline_sim_harness.py``，用例本体见 ``test_cache_hit_pipeline_simulation.py``。

替身的选择都是有意的：

* ``_StablePromptBuilder`` 的 system 用固定长文本（真实管线里 system 逐字节稳定），
  但聊天记录走**真实**渲染、尾部上下文块由它注入且每次重建都变化（模拟群档案/群友信息
  每轮重取快照）——「重建出来的历史行是否与上一轮逐字节相同」这条契约用真实现；
* ``_FakeChat`` 除显式字段外一律返回 ``None``，触发源模块的默认分支；用例可以按需
  覆盖字段（例如打开 ``ai_reply_check``）；
* ``_FakeSkillManager`` 只实现 ``SkillToolActivation`` / ``ReplyToolExecutor`` 真正用到
  的那几个方法，并提供两个「需要模型调用的工具」的模拟实现（按需加载后返回模拟内容）。
"""

from __future__ import annotations

from typing import Any, Iterable

from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment, MessageTypeEnum
from neobot_app.message.queue import MessageQueue
from neobot_app.prompt.role_messages import build_role_messages
from neobot_app.reply.orchestrator import ReplyOrchestrator
from neobot_app.willing.models import WillingDecision

QUEUE_KEY = "888888"
BOT_QQ = 10001

#: 稳定的 system 提示词：真实请求的 system 占最大头且跨轮逐字节稳定，所以这里用一个
#: 足够长的固定文本（只用于让「前缀被打破」掉的命中比例接近真实，内容本身不重要）。
SYSTEM_PROMPT = (
    "你是群聊里的聊天机器人，回复简短自然，像群友一样说话。\n"
    + "\n".join(
        f"【规则 {index}】"
        + "先想清楚再调用发送工具，不要输出草稿；不要复述别人的话；不要主动评价群友；"
        + "需要工具时用对应工具，做完任务后简短收尾。"
        for index in range(1, 13)
    )
)

#: 稳态命中的门槛
STEADY_HIT_FLOOR = 0.85

#: 事件开跑之前群里已有的消息条数（Bot 是被后来那条消息触发的，历史不是空的）
WARMUP_MESSAGES = 20


# ── 替身：配置 / 适配器 / 凭据 ────────────────────────────────────


class _FakeChat:
    """除显式字段外，所有配置属性默认返回 None（触发源模块的默认分支）。"""

    reply_mode = "agent"

    def __getattr__(self, name: str):
        return None


def _make_chat(**overrides: Any) -> _FakeChat:
    """带字段覆盖的假 Chat 配置（例如 ``ai_reply_check=True``）。"""
    chat = _FakeChat()
    for name, value in overrides.items():
        setattr(chat, name, value)
    return chat


class _FakeBot:
    nick_name = "Bot"


class _FakeConfig:
    def __init__(self, chat: Any = None) -> None:
        self.chat = chat if chat is not None else _FakeChat()
        self.bot = _FakeBot()


class _FakeAdapter:
    async def send(self, conversation_ref, payload, wait_response: bool = True):
        return {"status": "ok", "message_id": 2001}

    async def call_api(self, action, params):
        return {"status": "ok"}


class _FakeCredentialManager:
    """假装「凭据服务在、但当前没有可用凭据」：驱动自动审查的模型调用路径。"""

    def consume(self, **kwargs: Any) -> Any:
        return None


class _StablePromptBuilder:
    """system 稳定、聊天记录走**真实**渲染的角色消息构建器。

    群聊尾部上下文（模拟群档案/群友信息）在每次重建时取一份新快照并追加在聊天记录
    之后：内容会变（带刷新编号），但位置在历史之后，因此不应打断前缀缓存。
    """

    def __init__(self) -> None:
        self.context_refreshes = 0

    async def build_group_chat_prompt(self, *, context_blocks=None, **kwargs):
        self.context_refreshes += 1
        if context_blocks is not None:
            context_blocks.append(
                {
                    "role": "user",
                    "content": (
                        "<群聊档案>\n群名：缓存仿真群（活跃）\n"
                        f"群记忆（第 {self.context_refreshes} 次刷新）：最近在聊前缀缓存、"
                        "工具调用与自动压缩。\n</群聊档案>"
                    ),
                }
            )
            context_blocks.append(
                {
                    "role": "user",
                    "content": "<群友信息>\n群友0：爱提问；群友1：爱刷屏；群友2：潜水。\n</群友信息>",
                }
            )
        return SYSTEM_PROMPT

    async def build_friend_chat_prompt(self, *, context_blocks=None, **kwargs):
        return SYSTEM_PROMPT

    async def build_group_chat_messages(
        self,
        *,
        group_id: str,
        message_queue: MessageQueue,
        numbering=None,
        last_reply_message_id=None,
        all_new: bool = False,
        bot_account: int = 0,
        include_image_markers: bool = False,
    ):
        return build_role_messages(
            message_queue,
            str(group_id),
            numbering=numbering,
            bot_account=int(bot_account or 0),
            last_reply_message_id=last_reply_message_id,
            all_new=all_new,
            include_image_markers=include_image_markers,
        )

    async def build_friend_chat_messages(
        self,
        *,
        user_id: str,
        message_queue: MessageQueue,
        numbering=None,
        last_reply_message_id=None,
        all_new: bool = False,
        bot_account: int = 0,
        include_image_markers: bool = False,
    ):
        return build_role_messages(
            message_queue,
            str(user_id),
            numbering=numbering,
            bot_account=int(bot_account or 0),
            last_reply_message_id=last_reply_message_id,
            all_new=all_new,
            include_image_markers=include_image_markers,
        )


class _FakeSkillManager:
    """最小技能管理器 + 两个「需要模型调用」的模拟技能工具。

    只实现 ``SkillToolActivation`` / ``ReplyToolExecutor`` 真正用到的那几个方法；
    ``execute`` 返回模拟内容（模型调用类工具的结果），并记录实际执行过的调用。
    """

    RESIDENT = "sim_base"
    DEFERRED = ("sim_deferred", "sim_search")

    TOOLS = {
        RESIDENT: ["sim_base__ping"],
        "sim_deferred": ["sim_deferred__work"],
        "sim_search": ["sim_search__query"],
    }
    TOOL_PARAMS = {
        "sim_base__ping": {},
        "sim_deferred__work": {"task": "string"},
        "sim_search__query": {"query": "string"},
    }

    def __init__(self) -> None:
        self.executed: list[tuple[str, dict]] = []

    @property
    def skill_names(self) -> list[str]:
        """与真实 ``SkillManager`` 一致：属性而不是方法。"""
        return [self.RESIDENT, *self.DEFERRED]

    def is_tool_deferred(self, name: str) -> bool:
        return name in self.DEFERRED

    @property
    def deferred_skill_names(self) -> list[str]:
        return list(self.DEFERRED)

    def skill_tool_names(self, name: str) -> list[str]:
        return list(self.TOOLS.get(name, ()))

    def get_tools(self, activated: Iterable[str] | None = None, *, resident=None) -> list[dict]:
        names = list(self.TOOLS[self.RESIDENT])
        for skill in sorted(set(activated or ())):
            if skill in self.DEFERRED:
                names.extend(self.TOOLS[skill])
        definitions = []
        for name in names:
            properties = {
                key: {"type": "string"} for key in self.TOOL_PARAMS.get(name, {})
            }
            definitions.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"模拟工具 {name}",
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": list(properties),
                        },
                    },
                }
            )
        return definitions

    def get(self, name: str):
        return None

    def is_session_tool(self, name: str) -> bool:
        return False

    def get_instructions(self, hidden=None) -> str:
        return "- sim_deferred：整理群聊要点\n- sim_search：模拟搜索资料"

    def get_skill_instructions(self, name: str) -> str:
        return f"{name} 使用说明：直接调用模拟工具即可。"

    async def execute(self, name: str, args: dict, token: Any = None) -> str:
        """模型调用类工具的模拟实现：返回确定、可断言的模拟内容。"""
        self.executed.append((name, dict(args or {})))
        if name == "sim_base__ping":
            return "pong（模拟常驻工具返回）"
        if name == "sim_deferred__work":
            return f"模拟技能结果：已整理要点（task={args.get('task', '')}）"
        if name == "sim_search__query":
            return f"模拟搜索结果：关于「{args.get('query', '')}」命中 2 条资料"
        return f"模拟未知工具结果：{name}"


def _make_orchestrator(
    provider: Any,
    *,
    skill_manager: Any = None,
    chat: Any = None,
    credential_manager: Any = None,
    willing_service: Any = None,
) -> ReplyOrchestrator:
    return ReplyOrchestrator(
        adapter=_FakeAdapter(),
        prompt_builder=_StablePromptBuilder(),
        provider=provider,
        config=_FakeConfig(chat=chat),
        skill_manager=skill_manager,
        willing_service=willing_service,
        credential_manager=credential_manager,
        logger=None,
    )


# ── 假消息队列 / 决策 ──────────────────────────────────────────────


def _group_message(message_id: int, text: str, user_id: int) -> GroupMessage:
    return GroupMessage(
        message_type=MessageTypeEnum.group,
        message_id=message_id,
        user_id=user_id,
        group_id=int(QUEUE_KEY),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
        sender=PostMessageMessagesender(user_id=user_id, nickname=f"群友{user_id % 100}"),
    )


def _speaker_id(message_id: int) -> int:
    """发言的群友 QQ：三个活跃用户轮流出场，且**永远不等于 Bot 账号**。"""
    return 20000 + message_id % 3


def _make_queue(*, max_size: int = 200) -> MessageQueue:
    return MessageQueue(
        max_size=max_size,
        timestamp_interval_seconds=100_000_000,
        bot_account=BOT_QQ,
    )


def _make_decision() -> WillingDecision:
    return WillingDecision(
        manager_name="test",
        probability=1.0,
        should_reply=True,
        reasons=("仿真触发",),
    )
