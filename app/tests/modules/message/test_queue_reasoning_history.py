"""模型思考（reason content）进队列历史：回填规则、身份稳定与总结 transcript 渲染。

对应实现：

- ``message/queue_parts/common.py``：``SelfSentToolCall.reasoning``（进程内字段，不落库）；
- ``message/queue_parts/history.py``：``entry_identities`` / ``attach_turn_reasoning``；
- ``message/queue_parts/text.py`` + ``diff.py``：``verbose_tools=True`` 的总结渲染
  （工具名 + 成败 + 参数 + 结果 + 思考，按 ``SUMMARY_*_MAX_CHARS`` 限长）。
"""

from __future__ import annotations

from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment

from neobot_app.message.queue import MessageQueue, QueueEntryType, SelfSentToolCall
from neobot_app.message.queue_parts.text import (
    SUMMARY_REASONING_MAX_CHARS,
    SUMMARY_TOOL_ARGS_MAX_CHARS,
    SUMMARY_TOOL_RESULT_MAX_CHARS,
)

KEY = "42"
BOT_QQ = 10001
SECRET = "内部机密查询内容"
REASONING = "用户问的是天气，先搜一下再决定要不要发图"


def _user(index: int) -> GroupMessage:
    return GroupMessage(
        message_id=index,
        user_id=20000 + index,
        group_id=int(KEY),
        sender=PostMessageMessagesender(user_id=20000 + index, nickname="小明"),
        message=[MessageSegment(type="text", data={"text": f"消息{index}"})],
        raw_message=f"消息{index}",
    )


def _bot_message(index: int, text: str) -> GroupMessage:
    return GroupMessage(
        message_id=-index,
        user_id=BOT_QQ,
        group_id=int(KEY),
        sender=PostMessageMessagesender(user_id=BOT_QQ, nickname="Bot"),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
    )


def _record(
    *,
    call_id: str = "call_1",
    name: str = "web_search",
    ok: bool = True,
    reasoning: str = "",
) -> SelfSentToolCall:
    return SelfSentToolCall(
        name=name,
        arguments={"query": SECRET},
        result={"ok": ok, "value": "机密结果"},
        ok=ok,
        compact=True,
        call_id=call_id,
        reasoning=reasoning,
    )


def _tool_entries(queue: MessageQueue) -> list:
    return [entry for entry in queue.entries(KEY) if entry.kind == QueueEntryType.TOOL_CALL]


# ── 思考回填：只写本轮新条目 ────────────────────────────────────────


def test_attach_turn_reasoning_writes_only_new_entries() -> None:
    """本轮开始前就在队列里的条目一个字都不改；本轮新增的才附上思考。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_old"))
    known = queue.entry_identities(KEY)

    queue.push_tool_call(KEY, _record(call_id="call_new"))
    attached = queue.attach_turn_reasoning(KEY, REASONING, known_identities=known)

    assert attached == 1
    by_call = {entry.tool_call.call_id: entry.tool_call for entry in _tool_entries(queue)}
    assert by_call["call_old"].reasoning == ""
    assert by_call["call_new"].reasoning == REASONING


def test_attach_turn_reasoning_is_idempotent() -> None:
    """同一轮多次调用不重复写：已有思考的条目保持第一次的值。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1"))

    assert queue.attach_turn_reasoning(KEY, REASONING) == 1
    assert queue.attach_turn_reasoning(KEY, "换一段思考") == 0
    assert _tool_entries(queue)[0].tool_call.reasoning == REASONING


def test_attach_turn_reasoning_skips_entries_without_tool_call() -> None:
    """普通聊天消息没有工具调用记录：思考没有落点，也不该造出空壳。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push(KEY, _user(1), occurred_at=1_700_000_000)

    assert queue.attach_turn_reasoning(KEY, REASONING) == 0
    assert queue.entries(KEY)[0].tool_call is None


def test_attach_turn_reasoning_ignores_blank_text() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1"))

    assert queue.attach_turn_reasoning(KEY, "   ") == 0
    assert _tool_entries(queue)[0].tool_call.reasoning == ""


def test_attach_turn_reasoning_covers_self_sent_messages() -> None:
    """带工具元数据的自身发言（send_reply 等）同样带上思考，且只写本轮新增的那条。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push(
        KEY,
        _bot_message(1, "在的"),
        tool_call=_record(call_id="call_say1", name="send_reply"),
        occurred_at=1_700_000_000,
    )
    known = queue.entry_identities(KEY)

    queue.push(
        KEY,
        _bot_message(2, "还有事吗"),
        tool_call=_record(call_id="call_say2", name="send_reply"),
        occurred_at=1_700_000_100,
    )

    assert queue.attach_turn_reasoning(KEY, REASONING, known_identities=known) == 1

    entries = [entry for entry in queue.entries(KEY) if entry.tool_call is not None]
    assert [entry.tool_call.reasoning for entry in entries] == ["", REASONING]


def test_attach_turn_reasoning_reaches_evicted_buffer() -> None:
    """被挤出窗口的工具调用（进待压缩缓冲）照样拿到思考，压缩才读得到。"""
    queue = MessageQueue(max_size=1, bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1"))
    queue.push(KEY, _user(1), occurred_at=1_700_000_000)  # 挤出窗口 → 待压缩缓冲

    pending = queue.pending_evicted_entries(KEY)
    assert [entry.tool_call.call_id for entry in pending] == ["call_1"]

    assert queue.attach_turn_reasoning(KEY, REASONING) == 1
    assert queue.pending_evicted_entries(KEY)[0].tool_call.reasoning == REASONING


# ── 身份稳定：回填思考不算换一条 ────────────────────────────────────


def test_attach_turn_reasoning_keeps_entry_identity() -> None:
    """身份只由稳定字段构成（call_id / message_id）：附上思考后身份不变。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1"))
    queue.push_tool_call(KEY, _record(call_id="call_2"))
    before = {queue.entry_identity(entry) for entry in queue.entries(KEY)}

    assert queue.attach_turn_reasoning(KEY, REASONING) == 2

    after = {queue.entry_identity(entry) for entry in queue.entries(KEY)}
    assert after == before
    # 身份不变 → 已被总结覆盖的条目仍然被认成同一条（换段思考不会重新进压缩候选）
    assert all(identity.startswith("tool_call:call_") for identity in after)


# ── 克隆 / 渲染视图：思考跟着条目走 ──────────────────────────────────


def test_clone_and_view_keep_reasoning() -> None:
    """deepcopy 克隆与渲染视图都带着思考（重建点读得到同一段思考）。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1", reasoning=REASONING))

    cloned = queue.clone(KEY)
    view = queue.view_with_entries(KEY, queue.entries(KEY))

    for candidate in (cloned, view):
        entries = [
            entry for entry in candidate.entries(KEY) if entry.kind == QueueEntryType.TOOL_CALL
        ]
        assert entries[0].tool_call.reasoning == REASONING
    # 克隆是独立副本：给克隆换思考不影响源队列
    cloned_entries = [
        entry for entry in cloned.entries(KEY) if entry.kind == QueueEntryType.TOOL_CALL
    ]
    cloned_entries[0].tool_call.reasoning = "另一段思考"
    assert _tool_entries(queue)[0].tool_call.reasoning == REASONING


# ── 总结 transcript：verbose 渲染带完整工具信息与思考 ────────────────


def test_verbose_transcript_renders_tool_arguments_result_and_reasoning() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1", reasoning=REASONING))

    text = queue._entries_to_text(queue.entries(KEY), verbose_tools=True)

    assert "[工具调用] web_search 成功" in text
    assert f'参数={{"query": "{SECRET}"}}' in text
    assert "结果=" in text and "机密结果" in text
    assert f"思考={REASONING}" in text


def test_verbose_transcript_marks_failed_tool_call() -> None:
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1", ok=False, reasoning=REASONING))

    text = queue._entries_to_text(queue.entries(KEY), verbose_tools=True)

    assert "[工具调用] web_search 失败" in text
    assert '"ok": false' in text
    assert f"思考={REASONING}" in text


def test_verbose_transcript_includes_self_sent_tool_details() -> None:
    """自身发言（self-sent）在总结里既有正文，也有这次工具调用的参数/结果/思考。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push(
        KEY,
        _bot_message(1, "今晚九点集合"),
        tool_call=SelfSentToolCall(
            name="send_reply",
            arguments={"text": "今晚九点集合"},
            result={"ok": True, "message_id": "77"},
            ok=True,
            call_id="call_say",
            reasoning=REASONING,
        ),
        occurred_at=1_700_000_000,
    )

    text = queue._entries_to_text(queue.entries(KEY), verbose_tools=True)

    assert "今晚九点集合" in text
    assert "[工具调用] send_reply 成功" in text
    assert "参数=" in text and '"message_id": "77"' in text
    assert f"思考={REASONING}" in text


def test_default_transcript_stays_compact() -> None:
    """默认渲染（to_text / diff / wait 增量）不变：只有工具名与成败。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(KEY, _record(call_id="call_1", reasoning=REASONING))

    text = queue.to_text(KEY)

    assert "[工具调用] web_search 成功" in text
    assert SECRET not in text and "机密结果" not in text and REASONING not in text


def test_verbose_transcript_clips_oversized_payloads() -> None:
    """超长参数/结果/思考都被限长（单行），不会把整段 transcript 撑爆。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(
        KEY,
        SelfSentToolCall(
            name="read_file",
            arguments={"path": "x" * 50_000},
            result={"ok": True, "value": "y" * 50_000},
            ok=True,
            call_id="call_big",
            reasoning="思考思考" * 5_000,
        ),
    )

    text = queue._entries_to_text(queue.entries(KEY), verbose_tools=True)
    line = next(item for item in text.splitlines() if item.startswith("[工具调用]"))

    assert "…" in line
    args_part = line.split("参数=")[1].split(" · ")[0]
    result_part = line.split("结果=")[1].split(" · ")[0]
    reasoning_part = line.split("思考=")[1]
    assert len(args_part) <= SUMMARY_TOOL_ARGS_MAX_CHARS
    assert len(result_part) <= SUMMARY_TOOL_RESULT_MAX_CHARS
    assert len(reasoning_part) <= SUMMARY_REASONING_MAX_CHARS
    assert "\n" not in line
