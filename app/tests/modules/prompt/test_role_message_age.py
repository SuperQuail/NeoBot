"""历史行的时间标注：绝对时间戳（前缀缓存稳定版）。

旧实现是**相对年龄**（``[刚刚]`` / ``[3分钟前]``），参考点是「本快照最新一条消息」：
每来一条新消息，参考点前移，所有旧行的年龄串都会重算 ⇒ 上一轮已经渲染出去的
历史行文本全变了 ⇒ 前缀缓存从第一条 user 消息起整段作废。

现在行首标注的是该消息**自己**的绝对时间（由 occurred_at 直接格式化），只依赖这一
条消息，因此同一 message_id 在任何一轮渲染出的字节都相同：新消息到达不重写旧行。
"""

from __future__ import annotations

import json
import time

import pytest
from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment

import neobot_app.time_context as time_context
from neobot_app.message.numbering import MessageNumbering
from neobot_app.message.queue import MessageQueue
from neobot_app.prompt.role_messages import (
    _format_message_time,
    build_role_messages,
    build_role_messages_from_entries,
)

KEY = "888888"
BASE = 1_700_000_000
#: BASE 在 LOCAL_TIMEZONE(+8) 下的绝对时间戳：2023-11-15 06:13:20
BASE_STAMP = "11-15 06:13"


def _message(message_id: int, text: str = "消息", *, user_id: int = 10001, nickname: str = "群友"):
    return GroupMessage(
        message_id=message_id,
        user_id=user_id,
        group_id=int(KEY),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
        sender=PostMessageMessagesender(user_id=user_id, nickname=nickname),
    )


def _queue(messages: list[tuple[int, GroupMessage]], *, bot_account: int = 0) -> MessageQueue:
    """按 (occurred_at, message) 顺序入队；固定时间戳间隔，避免额外的 TS 行。"""
    queue = MessageQueue(timestamp_interval_seconds=10**9, bot_account=bot_account)
    for occurred_at, message in messages:
        queue.push(KEY, message, occurred_at=occurred_at)
    return queue


def _user_lines(messages: list[dict[str, str]]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "user" and "[msg_id=" in m["content"]]


def test_history_lines_carry_their_own_absolute_time():
    queue = _queue([(BASE, _message(1, "旧问题")), (BASE + 14 * 60, _message(2, "新消息"))])

    lines = _user_lines(build_role_messages(queue, KEY))

    assert f"[{BASE_STAMP}]" in lines[0]
    assert "[11-15 06:27]" in lines[1]
    # 相对年龄不再出现在历史行里（它每轮都会重写旧行）
    assert "分钟前" not in lines[0] and "刚刚" not in lines[1]


def test_new_message_does_not_rewrite_previous_history_lines():
    """核心回归：新消息到达后，上一轮渲染出的旧历史行必须逐字节不变。"""
    numbering = MessageNumbering(bot_account=999)
    queue = _queue([(BASE, _message(1, "第一条")), (BASE + 60, _message(2, "第二条"))])

    first_round = build_role_messages(queue, KEY, numbering=numbering, bot_account=999)

    queue.push(KEY, _message(3, "第三条"), occurred_at=BASE + 3600)
    second_round = build_role_messages(queue, KEY, numbering=numbering, bot_account=999)

    assert second_round[: len(first_round)] == first_round
    assert f"[{BASE_STAMP}]" in _user_lines(second_round)[0]
    assert "[11-15 07:13]" in _user_lines(second_round)[2]


def test_render_is_independent_of_wall_clock(monkeypatch):
    """A1 缓存安全护栏：同一队列快照 + 两个相差数小时的假时钟 -> 逐字节一致。"""
    queue = _queue([(BASE, _message(1)), (BASE + 300, _message(2))])

    monkeypatch.setattr(time, "time", lambda: 0)
    monkeypatch.setattr(time_context, "epoch_seconds_int", lambda: 0)
    first = build_role_messages(queue, KEY)

    monkeypatch.setattr(time, "time", lambda: 4_102_444_800)
    monkeypatch.setattr(time_context, "epoch_seconds_int", lambda: 4_102_444_800)
    second = build_role_messages(queue, KEY)

    assert first == second


def test_all_new_without_last_reply_still_carries_time():
    queue = _queue([(BASE, _message(1)), (BASE + 3600, _message(2))])

    lines = _user_lines(build_role_messages(queue, KEY, all_new=True))

    assert f"[{BASE_STAMP}]" in lines[0]
    assert "[11-15 07:13]" in lines[1]


def test_assistant_lines_stay_free_of_any_annotation():
    bot = _message(2, "我回复过了", user_id=999, nickname="Bot")
    queue = _queue([(BASE, _message(1, "问题")), (BASE + 60, bot)], bot_account=999)

    messages = build_role_messages(queue, KEY, bot_account=999)
    assistant = [m for m in messages if m["role"] == "assistant"]
    assert len(assistant) == 1
    assert assistant[0]["content"] == ""
    call = assistant[0]["tool_calls"][0]
    assert call["function"]["name"] == "send_reply"
    arguments = json.loads(call["function"]["arguments"])
    assert arguments["text"] == "我回复过了"
    assert "分钟前" not in arguments["text"] and "[msg_id=" not in arguments["text"]


def test_quoted_message_carries_its_own_time():
    quoted = _message(1, "旧引用", nickname="用户甲")
    quoted.time = BASE
    main = _message(2, "新回复", nickname="用户乙")
    main.message = [
        MessageSegment(type="reply", data={"id": "1"}),
        MessageSegment(type="text", data={"text": "新回复"}),
    ]
    queue = _queue([(BASE, quoted), (BASE + 600, main)])
    queue.entries(KEY)[-1].replied_messages = [quoted]

    lines = _user_lines(build_role_messages(queue, KEY))

    assert any(
        "[被回复消息]" in line and f"[{BASE_STAMP}]" in line for line in lines
    )


def test_incremental_build_time_does_not_depend_on_the_window():
    """增量构建只看消息自己的时间：与全量上下文里的「最新一条」无关。"""
    queue = _queue([(BASE, _message(1)), (BASE + 900, _message(2))])
    entries = queue.entries(KEY)

    lines = _user_lines(build_role_messages_from_entries(entries[-1:], queue, KEY))

    assert lines and "[11-15 06:28]" in lines[0]


@pytest.mark.parametrize(
    "occurred_at,expected",
    [
        (None, ""),
        (BASE, BASE_STAMP),
        (BASE - 60, "11-15 06:12"),
        (BASE - 3600, "11-15 05:13"),
        (BASE - 86400, "11-14 06:13"),
        (BASE + 100, "11-15 06:15"),  # 未来时间（时钟回拨）照实渲染，不出现负数
    ],
)
def test_format_message_time_is_pure_function_of_occurred_at(occurred_at, expected):
    assert _format_message_time(occurred_at) == expected
