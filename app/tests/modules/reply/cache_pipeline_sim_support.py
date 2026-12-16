"""管线层缓存命中率仿真的共享设施：替身、工厂、门槛常量。

这是 ``test_cache_hit_pipeline_simulation.py`` 的测试支持模块（不以 ``test_`` 开头，
不会被 pytest 收集）。拆出来的理由是 PR 体积门禁：单个代码文件本次新增超过 800 行即阻断，
所以「设施」与「用例」分开放——观测（请求序列 → 前缀命中率）、假 provider、事件驱动
见 ``cache_pipeline_sim_harness.py``，用例本体见 ``test_cache_hit_pipeline_simulation.py``。

替身的选择都是有意的：

* ``_StablePromptBuilder`` 的 system 用固定文本（真实管线里 system 逐字节稳定，每轮会变的
  块走尾部上下文），但聊天记录走**真实**渲染——缓存命中取决于「重建出来的历史行是否与上一轮
  逐字节相同」，用常量替身会把这条最关键的契约整个绕过去；
* ``_FakeChat`` 除显式字段外一律返回 ``None``，触发源模块的默认分支；
* ``_FakeSkillManager`` 只实现 ``SkillToolActivation`` / ``ReplyToolExecutor`` 真正用到的
  那几个方法，够跑「模型按需加载技能 → 管线重建 → 工具表是否一致」这条路。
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

#: 稳定的 system 提示词：真实管线里 system 是逐字节稳定的（每轮会变的块走尾部上下文），
#: 这里用固定文本等价替代，好让命中率只反映「前缀是否纯追加」。
SYSTEM_PROMPT = "你是群聊里的聊天机器人，回答简短自然。\n（稳定 system 提示词）"

#: 稳态命中的门槛（见各用例断言）

STEADY_HIT_FLOOR = 0.85

#: 一次性往请求尾部追加一大段内容（注入总结检查点）的那一轮：请求边长，
#: 单轮命中率按 ``len(上一轮) / len(本轮)`` 打折，门槛单独放宽
INJECTED_BLOCK_HIT_FLOOR = 0.80

#: 事件开跑之前群里已有的消息条数（Bot 是被后来那条消息触发的，历史不是空的）
WARMUP_MESSAGES = 20


# ── 替身：配置 / 适配器 / 提示词构建 ────────────────────────────────


class _FakeChat:
    """除显式字段外，所有配置属性默认返回 None（触发源模块的默认分支）。"""

    reply_mode = "agent"

    def __getattr__(self, name: str):
        return None


class _FakeBot:
    nick_name = "Bot"


class _FakeConfig:
    chat = _FakeChat()
    bot = _FakeBot()


class _FakeAdapter:
    async def send(self, conversation_ref, payload, wait_response: bool = True):
        return {"status": "ok", "message_id": 2001}

    async def call_api(self, action, params):
        return {"status": "ok"}


class _StablePromptBuilder:
    """system 稳定、聊天记录走**真实**渲染的角色消息构建器。

    历史渲染必须是真的：缓存命中取决于「重建出来的历史行是否与上一轮逐字节相同」，
    用常量替身会把这条最关键的契约整个绕过去。
    """

    async def build_group_chat_prompt(self, **kwargs):
        return SYSTEM_PROMPT

    async def build_friend_chat_prompt(self, **kwargs):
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
    """最小技能管理器：一个常驻技能 + 一个按需加载技能（``skills__load_tools`` 可加载）。

    只实现 ``SkillToolActivation`` / ``ReplyToolExecutor`` 真正用到的那几个方法，够跑
    「模型按需加载技能 → 管线重建 → 工具表是否一致」这条路。
    """

    RESIDENT = "sim_base"
    DEFERRED = "sim_deferred"

    #: 常驻技能工具 vs 按需技能工具
    TOOLS = {RESIDENT: ["sim_base__ping"], DEFERRED: ["sim_deferred__work"]}

    @property
    def skill_names(self) -> list[str]:
        """与真实 ``SkillManager`` 一致：属性而不是方法（``SkillToolActivation.load`` 直接迭代它）。"""
        return [self.RESIDENT, self.DEFERRED]

    def is_tool_deferred(self, name: str) -> bool:
        return name == self.DEFERRED

    @property
    def deferred_skill_names(self) -> list[str]:
        return [self.DEFERRED]

    def skill_tool_names(self, name: str) -> list[str]:
        return list(self.TOOLS.get(name, ()))

    def get_tools(self, activated: Iterable[str] | None = None, *, resident=None) -> list[dict]:
        names = list(self.TOOLS[self.RESIDENT])
        if self.DEFERRED in set(activated or ()):
            names.extend(self.TOOLS[self.DEFERRED])
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name in names
        ]

    def get(self, name: str):
        """``agent_tools`` 共享技能探测：本替身一个都没有。"""
        return None

    def get_instructions(self, hidden=None) -> str:
        """技能索引：内容不参与本用例的断言，留空以免干扰 system 提示词稳定性。"""
        return ""

    def get_skill_instructions(self, name: str) -> str:
        return ""


def _make_orchestrator(provider: Any, *, skill_manager: Any = None) -> ReplyOrchestrator:
    return ReplyOrchestrator(
        adapter=_FakeAdapter(),
        prompt_builder=_StablePromptBuilder(),
        provider=provider,
        config=_FakeConfig(),
        skill_manager=skill_manager,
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
    """发言的群友 QQ：三个活跃用户轮流出场，且**永远不等于 Bot 账号**。

    撞上 ``BOT_QQ`` 会让这条用户消息被渲染成「我自己发的」，历史里多出一条
    assistant + tool 的自身发言记录，整条仿真就失真了。
    """
    return 20000 + message_id % 3


def _make_queue(*, max_size: int = 200) -> MessageQueue:
    return MessageQueue(
        max_size=max_size,
        # 时间戳条目按间隔插入；写成一个不会触发的间隔，免得干扰消息编号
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
