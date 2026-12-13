"""wait/挂起增量注入：Bot 自身发送不应被渲染成「期间收到的新消息」。"""

from __future__ import annotations

from neobot_contracts.models import ConversationRef

from neobot_app.message.numbering import MessageNumbering
from neobot_app.message.queue import MessageQueue
from neobot_app.message.self_sent import build_self_sent_message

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
