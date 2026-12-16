"""前缀稳定性（只追加）：system 逐字节稳定、历史只增不改、动态内容只在尾部。

对应「以现代 harness 为参考，只追加，不改变前缀缓存」的改造，四条验收：

1. system 在每个会话（或管线重建点）内逐字节稳定 —— 群档案 / 群管理状态 / 本轮
   技能 / 允许工具 / @ 提示无论怎么变，system 都不变；
2. 每轮变化的动态内容只出现在尾部（聊天记录之后），不落在历史之前；
3. 消息编号跨轮稳定（同一 message_id 终生同一个编号，窗口滑动不平移）；
4. 历史行文本跨轮稳定（绝对时间戳，不会因为来了新消息而重写旧行）。
"""

from __future__ import annotations

import pytest
from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment

from neobot_app.config.schemas.bot import BotConfig
from neobot_app.message.queue import MessageQueue
from neobot_app.prompt.assembly import assemble_initial_messages
from neobot_app.prompt.builder import PromptBuilder
from neobot_app.prompt.composer import PromptComposer, make_context
from neobot_app.prompt.context import Scope
from neobot_app.prompt.session_numbering import SessionNumberingRegistry, window_message_ids
from neobot_app.runtime.compact import COMPACT_MARKER_CLOSE, COMPACT_MARKER_OPEN

KEY = "888888"
BOT = 999
BASE = 1_700_000_000


class _MutableProfileService:
    """档案替身：群档案 / 群管理状态 / 成员列表都可变（模拟记忆系统改写）。"""

    def __init__(self) -> None:
        self.group_info = "群档案 v1"
        self.admin_status = "你不是该群管理员"
        self.member_list = "成员列表：小明、小红"
        self.owner = "群主：老王（QQ：10086）"

    async def get_group_name(self, group_id):
        return "测试群名"

    async def render_group_member_list(
        self, group_id, message_queue, *, archive_fetch_window=None, include_archives=False
    ):
        return self.member_list

    async def render_bot_group_admin_status(self, group_id, bot_account, message_queue):
        return self.admin_status

    async def render_group_owner_text(self, group_id, message_queue):
        return self.owner

    async def ensure_user_profile(self, user_id):
        raise AssertionError("群聊用例不应该读个人档案")


class _GroupMemory:
    """群记忆档案替身（builder 的 archive_memory_service）。"""

    def __init__(self, profile: _MutableProfileService) -> None:
        self._profile = profile

    async def get(self, table, key):
        from types import SimpleNamespace

        return SimpleNamespace(value=self._profile.group_info)


def _message(message_id: int, text: str) -> GroupMessage:
    return GroupMessage(
        message_id=message_id,
        user_id=10001,
        group_id=int(KEY),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
        sender=PostMessageMessagesender(user_id=10001, nickname="群友"),
    )


def _queue(max_size: int = 100) -> MessageQueue:
    return MessageQueue(
        max_size=max_size,
        timestamp_interval_seconds=10**9,
        bot_account=BOT,
    )


def _builder(profile: _MutableProfileService) -> PromptBuilder:
    return PromptBuilder(
        BotConfig(),
        profile,
        archive_memory_service=_GroupMemory(profile),
    )


def _tail_blocks(composer: PromptComposer, store, *, dynamic: dict) -> list[dict[str, str]]:
    ctx = make_context(
        config=BotConfig(),
        store=store,
        scope=Scope.GROUP,
        dynamic=dict(dynamic),
        features={"agent_mode": True, "native_vision": False, "official_platform": False},
    )
    return composer.build_tail_messages(ctx)


async def _round(
    *,
    builder: PromptBuilder,
    composer: PromptComposer,
    store,
    registry: SessionNumberingRegistry,
    queue: MessageQueue,
    dynamic: dict,
    history_summary: str | None = None,
) -> list[dict]:
    """模拟一次管线重建：system + 聊天记录 + 尾部上下文（此刻才刷新快照）。"""
    numbering = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    registry.retain(KEY, window_message_ids(queue, KEY))
    context_blocks: list[dict[str, str]] = []
    system = await builder.build_group_chat_prompt(
        KEY,
        queue,
        numbering=numbering,
        context_blocks=context_blocks,
    )
    history = await builder.build_group_chat_messages(
        KEY, queue, numbering=numbering, bot_account=BOT
    )
    tail = [*context_blocks, *_tail_blocks(composer, store, dynamic=dynamic)]
    return assemble_initial_messages(
        system=system,
        history=history,
        tail_context=tail,
        history_summary=history_summary,
    )


def _history_texts(messages: list[dict]) -> list[str]:
    return [
        f"{m['role']}|{m.get('content')}|{sorted((m.get('tool_calls') or []), key=str)}"
        for m in messages
        if m["role"] != "system"
    ]


# ── 1. system 逐字节稳定 ────────────────────────────────────────────────────────


async def test_system_prompt_is_identical_across_rounds(prompt_store):
    """群档案变、管理状态变、本轮技能变、@ 状态变 —— system 一个字节都不许变。"""
    profile = _MutableProfileService()
    builder = _builder(profile)
    composer = PromptComposer(prompt_store)
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "在吗"), occurred_at=BASE)

    first = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="a" />', "allowed_tools": "tool_a"},
    )

    # 第二轮：群档案被改写、bot 被提权、模式命中新技能、本轮被 @
    profile.group_info = "群档案 v2（记忆系统刚改写）"
    profile.admin_status = "你是该群管理员"
    profile.owner = "群主：小红（QQ：10011）"
    profile.member_list = "成员列表：小明、小红、小刚"
    queue.push(KEY, _message(2, "新的消息"), occurred_at=BASE + 60)
    second = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={
            "available_skills": '<skill id="b" />',
            "allowed_tools": "tool_b, tool_c",
            "at_mention": True,
        },
    )

    assert first[0]["role"] == second[0]["role"] == "system"
    assert first[0]["content"] == second[0]["content"]
    # 这些易变内容一个都不许出现在 system 里
    for forbidden in ("群档案 v1", "群档案 v2", "你不是该群管理员", "你是该群管理员", "成员列表", "群主：", '<skill id='):
        assert forbidden not in second[0]["content"], forbidden


# ── 2. 动态内容只在尾部 ────────────────────────────────────────────────────────


async def test_context_and_dynamic_blocks_are_appended_after_history(prompt_store):
    profile = _MutableProfileService()
    builder = _builder(profile)
    composer = PromptComposer(prompt_store)
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "第一条"), occurred_at=BASE)
    queue.push(KEY, _message(2, "第二条"), occurred_at=BASE + 60)

    messages = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="x" />', "at_mention": True},
    )

    # 历史行以 "[msg_id=" 开头（system 里的编号说明示例不算，故跳过第 0 条）
    body = [str(m.get("content") or "") for m in messages[1:]]
    history_indexes = [i for i, text in enumerate(body) if text.startswith("[msg_id=")]
    context_index = next(i for i, text in enumerate(body) if "成员列表：小明、小红" in text)
    skill_index = next(i for i, text in enumerate(body) if '<skill id="x" />' in text)
    at_index = next(i for i, text in enumerate(body) if "这是@你的消息" in text)

    # 上下文与动态块都在历史之后（历史之前只有一个 system）
    assert messages[0]["role"] == "system"
    # 历史行连续成段（前面只可能有 "当前均为新消息" 标记），尾部块全部排在后面
    assert history_indexes == list(
        range(history_indexes[0], history_indexes[0] + len(history_indexes))
    ), history_indexes
    assert max(history_indexes) < min(context_index, skill_index, at_index)


async def test_second_round_prefix_is_byte_identical_to_first_round(prompt_store):
    """两轮对比：除新增消息与尾部上下文外，前缀（system + 旧历史）逐字节一致。"""
    profile = _MutableProfileService()
    builder = _builder(profile)
    composer = PromptComposer(prompt_store)
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "第一条"), occurred_at=BASE)

    first = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="a" />'},
    )
    first_history = _history_texts(first[1:])
    assert len(first) == 1 + len(first_history)  # system + (历史 + 尾部上下文)

    # 第二轮：多了一条消息，且尾部动态内容全换了
    profile.group_info = "群档案 v2"
    queue.push(KEY, _message(2, "新增的消息"), occurred_at=BASE + 120)
    second = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="b" />', "at_mention": True},
    )

    # system 相同；第一轮的全部历史行在第二轮里连位置带字节都不变
    assert second[0] == first[0]
    old_history_len = sum(
        1
        for m in first[1:]
        if str(m.get("content") or "").startswith("[msg_id=")
    )
    assert old_history_len == 1
    assert _history_texts(second[1:])[:old_history_len] == first_history[:old_history_len]
    # 新增的历史行紧跟在旧历史之后（追加，不重排）
    second_history = [
        str(m.get("content") or "")
        for m in second[1:]
        if str(m.get("content") or "").startswith("[msg_id=")
    ]
    assert len(second_history) == old_history_len + 1
    assert "新增的消息" in second_history[-1]
    # 旧的尾部动态块不再出现在第二轮里（尾部每轮重发）
    assert '<skill id="a" />' not in "".join(str(m.get("content") or "") for m in second)


# ── 3. 编号跨轮稳定 ────────────────────────────────────────────────────────────


def test_message_numbers_do_not_restart_or_shift_between_rounds():
    """同一 message_id 的编号跨轮不变；窗口滑动也不平移；新消息拿更大的号。"""
    registry = SessionNumberingRegistry()
    queue = _queue(max_size=2)
    queue.push(KEY, _message(1, "一"), occurred_at=BASE)
    queue.push(KEY, _message(2, "二"), occurred_at=BASE + 1)

    numbering = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    first_round = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    assert first_round is numbering  # 跨轮复用同一个寄存器
    assert first_round._assign_number(1) == 1
    assert first_round._assign_number(2) == 2
    registry.retain(KEY, window_message_ids(queue, KEY))

    # 窗口滚动：最旧的被挤掉，剩下的编号原样不动，新消息拿更大的号
    queue.push(KEY, _message(3, "三"), occurred_at=BASE + 2)
    third = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    registry.retain(KEY, window_message_ids(queue, KEY))

    assert third is numbering
    assert third._assign_number(3) == 3
    assert third.get_number(1) is None  # 窗口外的映射已被裁掉（编号不回退）
    assert third.get_number(3) == 3 and third.get_message_id(3) == 3
    # 窗口仍在的消息编号保持不变
    assert third.get_number(2) == 2


def test_reset_starts_a_new_numbering_session():
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "一"), occurred_at=BASE)
    numbering = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    assert numbering._assign_number(1) == 1

    registry.reset(KEY)

    fresh = registry.numbering_for(KEY, bot_account=BOT, queue=queue)
    assert fresh is not numbering
    assert fresh._assign_number(1) == 1


# ── 4. 历史行文本跨轮稳定 ──────────────────────────────────────────────────────


async def test_history_lines_are_not_rewritten_by_new_messages(prompt_store):
    profile = _MutableProfileService()
    builder = _builder(profile)
    composer = PromptComposer(prompt_store)
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "很久以前的消息"), occurred_at=BASE)

    first = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={},
    )
    first_line = next(
        str(m["content"])
        for m in first[1:]
        if str(m.get("content") or "").startswith("[msg_id=")
    )

    # 一小时后才来新消息：旧行的绝对时间戳不应该跟着变
    queue.push(KEY, _message(2, "一小时后的消息"), occurred_at=BASE + 3600)
    second = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={},
    )
    second_lines = [
        str(m["content"])
        for m in second[1:]
        if str(m.get("content") or "").startswith("[msg_id=")
    ]

    assert second_lines[0] == first_line
    assert "[11-15 06:13]" in second_lines[0]
    assert "[11-15 07:13]" in second_lines[1]
    assert "分钟前" not in second_lines[0] and "刚刚" not in second_lines[0]


@pytest.mark.parametrize(
    ("dynamic", "expected_block"),
    [
        ({"available_skills": '<skill id="a" />'}, '<skill id="a" />'),
        ({"allowed_tools": "tool_x"}, "仅允许：tool_x"),
        ({"at_mention": True}, "这是@你的消息"),
        ({"skill_instructions": "Skill 操作说明"}, "Skill 操作说明"),
    ],
)
def test_dynamic_blocks_never_reach_system(prompt_store, dynamic, expected_block):
    """每个动态块都只能从 build_tail_messages 出来，不能出现在 build_system。"""
    composer = PromptComposer(prompt_store)
    ctx = make_context(
        config=BotConfig(),
        store=prompt_store,
        scope=Scope.GROUP,
        dynamic=dict(dynamic),
        features={"agent_mode": True},
    )

    system = composer.build_system(ctx).text
    tail = [message["content"] for message in composer.build_tail_messages(ctx)]

    assert expected_block not in system
    assert any(expected_block in text for text in tail)


# ── 5. 历史总结检查点也守「只追加」：排在聊天记录之后 ──────────────────────────

SUMMARY_A = "## Primary Request and Intent\n- 早先的请求"
SUMMARY_B = "## Primary Request and Intent\n- 早先的请求（滚动压缩后的新版本）"


def _checkpoint_indexes(messages: list[dict]) -> list[int]:
    return [
        index
        for index, message in enumerate(messages)
        if COMPACT_MARKER_OPEN in str(message.get("content") or "")
    ]


def test_history_summary_checkpoint_is_appended_after_history():
    """检查点只能追加在聊天记录之后、尾部上下文之前，绝不落在 system 与历史之间。"""
    history = [
        {"role": "user", "content": "[msg_id=1] 旧消息"},
        {"role": "assistant", "content": "旧回复"},
    ]
    tail = [{"role": "user", "content": "群档案 v1"}]

    messages = assemble_initial_messages(
        system="S", history=history, tail_context=tail, history_summary=SUMMARY_A
    )

    assert messages[0] == {"role": "system", "content": "S"}
    # 历史原样紧跟 system：检查点没有插到它前面
    assert messages[1 : 1 + len(history)] == history
    assert _checkpoint_indexes(messages) == [1 + len(history)]
    assert SUMMARY_A in messages[1 + len(history)]["content"]
    assert COMPACT_MARKER_CLOSE in messages[1 + len(history)]["content"]
    # 尾部上下文仍然排在最后
    assert messages[-1] == tail[0]


def test_history_prefix_is_identical_whether_summary_appears_or_is_rewritten():
    """总结从无到有、从旧版换新版 —— system + 聊天记录这一段逐字节不变。"""
    history = [
        {"role": "user", "content": "[msg_id=1] 旧消息"},
        {"role": "assistant", "content": "旧回复"},
    ]
    tail = [{"role": "user", "content": "群档案 v1"}]
    prefix_len = 1 + len(history)

    plain = assemble_initial_messages(system="S", history=history, tail_context=tail)
    added = assemble_initial_messages(
        system="S", history=history, tail_context=tail, history_summary=SUMMARY_A
    )
    rewritten = assemble_initial_messages(
        system="S", history=history, tail_context=tail, history_summary=SUMMARY_B
    )

    assert plain[:prefix_len] == added[:prefix_len] == rewritten[:prefix_len]
    assert _checkpoint_indexes(plain) == []
    assert _checkpoint_indexes(added) == [prefix_len]
    assert _checkpoint_indexes(rewritten) == [prefix_len]


def test_blank_summary_keeps_the_default_path_byte_identical():
    """空白总结不占位：与没传 history_summary 的默认路径逐字节一致。"""
    history = [{"role": "user", "content": "[msg_id=1] 旧消息"}]
    tail = [{"role": "user", "content": "群档案 v1"}]

    plain = assemble_initial_messages(system="S", history=history, tail_context=tail)
    blank = assemble_initial_messages(
        system="S", history=history, tail_context=tail, history_summary="  \n\t "
    )

    assert blank == plain
    assert _checkpoint_indexes(blank) == []


def test_session_prefix_matching_still_reaches_the_history_after_a_new_summary():
    """Agno session 的顺序匹配：换了新总结也只重发检查点与尾部，不重发整段历史。

    检查点若落在历史之前，``known_prefix_length`` 第一条就在会话里找不到
    ⇒ ``matched = 0`` ⇒ 整段历史被重新下发，session 里写出第二份重复历史。
    """
    from neobot_app.reply.agno_adapter.session import dict_signature, known_prefix_length

    history = [
        {"role": "user", "content": "[msg_id=1] 第一条"},
        {"role": "assistant", "content": "第一条的回复"},
        {"role": "user", "content": "[msg_id=2] 第二条"},
    ]

    # 上一轮：会话里已经带过整段历史 + 上一轮的尾部上下文
    seen = assemble_initial_messages(
        system="S",
        history=history,
        tail_context=[{"role": "user", "content": "群档案 v1"}],
    )
    known = [dict_signature(message) for message in seen[1:]]

    # 本轮：滚动压缩产出新总结，尾部上下文也换了一份
    current = assemble_initial_messages(
        system="S",
        history=history,
        tail_context=[{"role": "user", "content": "群档案 v2"}],
        history_summary=SUMMARY_B,
    )
    window = current[1:]
    matched = known_prefix_length(window, known)

    assert matched == len(history)  # 历史整段命中，新增的只有检查点 + 新尾部
    delta = window[matched:]
    assert _checkpoint_indexes(delta) == [0]  # 新增的第一条就是检查点
    assert len(delta) == 2


async def test_summary_round_keeps_system_and_history_prefix_byte_identical(prompt_store):
    """真实管线重建：注入总结那一轮的 system + 历史，与没有总结的一轮逐字节相同。"""
    profile = _MutableProfileService()
    builder = _builder(profile)
    composer = PromptComposer(prompt_store)
    registry = SessionNumberingRegistry()
    queue = _queue()
    queue.push(KEY, _message(1, "第一条"), occurred_at=BASE)
    queue.push(KEY, _message(2, "第二条"), occurred_at=BASE + 60)

    without_summary = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="a" />'},
    )
    with_summary = await _round(
        builder=builder,
        composer=composer,
        store=prompt_store,
        registry=registry,
        queue=queue,
        dynamic={"available_skills": '<skill id="a" />'},
        history_summary=SUMMARY_A,
    )

    history_indexes = [
        index
        for index, message in enumerate(with_summary)
        if str(message.get("content") or "").startswith("[msg_id=")
    ]
    assert len(history_indexes) == 2

    # 检查点排在全部历史行之后（尾部上下文之前）
    checkpoint_index = _checkpoint_indexes(with_summary)[0]
    assert checkpoint_index > max(history_indexes)
    assert _checkpoint_indexes(without_summary) == []

    # system 与历史（含行首的新消息标记）这一段逐字节一致：检查点没有挤进前缀
    assert with_summary[0] == without_summary[0]
    assert with_summary[1:checkpoint_index] == without_summary[1:checkpoint_index]
