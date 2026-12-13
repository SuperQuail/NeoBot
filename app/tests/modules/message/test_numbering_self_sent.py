"""wait/挂起增量注入：Bot 自身发送不应被渲染成「期间收到的新消息」。"""

from __future__ import annotations

import pytest

from neobot_contracts.models import ConversationRef

from neobot_app.bot_accounts import bind_bot_accounts
from neobot_app.message.numbering import MessageNumbering
from neobot_app.message.queue import MessageQueue
from neobot_app.message.self_sent import build_self_sent_message
from neobot_adapter.model.message import GroupMessage, MessageSegment, MessageTypeEnum

BOT = 10001
GROUP = "888888"


def test_apply_new_skips_self_sent_messages() -> None:
    queue = MessageQueue(max_size=10, bot_account=BOT)
    numbering = MessageNumbering(bot_account=BOT, queue=queue, queue_key=GROUP)
    message = build_self_sent_message(
        ConversationRef(kind="group", id=GROUP),
        "上证综指 3639.59",
        -1,
        bot_qq=BOT,
        bot_name="测试机器人",
    )
    queue.push(GROUP, message)

    assert numbering.apply_new(queue.entries(GROUP), queue) == ""


@pytest.fixture(autouse=True)
def _reset_bot_accounts():
    bind_bot_accounts(None, None)
    yield
    bind_bot_accounts(None, None)


def _message(user_id: int, self_id: int, text: str) -> GroupMessage:
    return GroupMessage(
        message_type=MessageTypeEnum.group,
        message_id=2,
        self_id=self_id,
        user_id=user_id,
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
        group_id=GROUP,
    )


def test_apply_new_uses_queue_accounts_when_self_id_differs() -> None:
    """队列账号集合里的发言即使 self_id 对不上，也不能当成新用户消息。"""
    queue = MessageQueue(max_size=10, bot_account=BOT)
    numbering = MessageNumbering(bot_account=None, queue=queue, queue_key=GROUP)
    queue.push(GROUP, _message(BOT, 99999, "我是机器人"))

    assert numbering.apply_new(queue.entries(GROUP), queue) == ""


def test_apply_new_still_renders_real_user_messages() -> None:
    queue = MessageQueue(max_size=10, bot_account=BOT)
    numbering = MessageNumbering(bot_account=BOT, queue=queue, queue_key=GROUP)
    queue.push(GROUP, _message(20001, 99999, "在吗"))

    text = numbering.apply_new(queue.entries(GROUP), queue)

    assert "在吗" in text
