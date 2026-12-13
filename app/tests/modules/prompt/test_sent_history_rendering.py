"""发送记录进入 transcript 后的形态：assistant.send_reply + tool 回执。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from neobot_contracts.models import ConversationRef
from neobot_contracts.ports.history import SentRecord

from neobot_app.message.history_recorder import SentHistoryRecorder
from neobot_app.message.queue import MessageQueue
from neobot_app.prompt.role_messages import build_role_messages

BOT = 10001
GROUP = "888888"


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(
            sent_history=SimpleNamespace(
                enabled=True,
                record_commands=True,
                max_chars=2000,
            )
        ),
        bot=SimpleNamespace(account=BOT, nick_name="测试机器人"),
    )


def _recorded_messages() -> list[dict]:
    queue = MessageQueue(max_size=100, bot_account=BOT)
    recorder = SentHistoryRecorder(
        config=_config(),
        group_queue=queue,
        friend_queue=queue,
        bot_name="测试机器人",
    )
    recorder.record(
        SentRecord(
            conversation=ConversationRef(kind="group", id=GROUP),
            text="上证综指 3639.59 +38.97 +1.08%\n数据源：雪球",
            origin="command:A股概况",
            kind="command",
            bot_account=BOT,
            message_id=42,
        )
    )
    return build_role_messages(queue, GROUP, bot_account=BOT)


def test_recorded_command_renders_as_send_reply_tool_history() -> None:
    messages = _recorded_messages()

    assistant = messages[-2]
    tool = messages[-1]

    assert assistant["role"] == "assistant"
    call = assistant["tool_calls"][0]
    assert call["function"]["name"] == "send_reply"
    arguments = json.loads(call["function"]["arguments"])
    assert "3639.59" in arguments["text"]

    assert tool["role"] == "tool"
    assert tool["tool_call_id"] == call["id"]
    receipt = json.loads(tool["content"])
    assert receipt["origin"] == "command:A股概况"
    assert receipt["verified"] is True
    assert receipt["message_id"] == "42"
