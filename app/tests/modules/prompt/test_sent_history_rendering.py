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


async def test_pipeline_order_user_then_recorded_reply() -> None:
    """入口顺序契约：用户命令入队后 flush，transcript 必须是 user → assistant → tool。"""
    from neobot_adapter.model.message import GroupMessage, MessageSegment, MessageTypeEnum

    from neobot_app.commands.model import Command
    from neobot_app.commands.registry import CommandRegistry
    from neobot_app.commands.service import CommandService

    class _Adapter:
        async def send(self, conversation, segments):
            from types import SimpleNamespace

            return SimpleNamespace(status="ok", data=SimpleNamespace(message_id=7))

    registry = CommandRegistry()

    async def handler(_ctx):
        return "上证综指 3639.59"

    registry.register(Command(name="行情", description="行情", handler=handler))
    queue = MessageQueue(max_size=20, bot_account=BOT, timestamp_interval_seconds=10_000_000)
    recorder = SentHistoryRecorder(
        config=_config(), group_queue=queue, friend_queue=queue, bot_name="测试机器人"
    )
    service = CommandService(
        config=SimpleNamespace(
            chat=SimpleNamespace(admin_accounts=[], sub_admin_accounts=[]),
            bot=SimpleNamespace(account=BOT, nick_name="测试机器人"),
        ),
        adapter=_Adapter(),
        registry=registry,
        register_builtins=False,
        sent_history=recorder,
    )
    inbound = GroupMessage(
        message_type=MessageTypeEnum.group,
        message_id=11,
        self_id=BOT,
        user_id=20001,
        message=[
            MessageSegment(type="at", data={"qq": str(BOT)}),
            MessageSegment(type="text", data={"text": " /行情"}),
        ],
        raw_message=f"[CQ:at,qq={BOT}] /行情",
        group_id=GROUP,
    )

    result = await service.handle_message(inbound, kind="group", queue_key=GROUP)
    # 模拟入口管线：先推用户消息，再 flush 命令回复记录。
    queue.push(GROUP, inbound)
    service.flush_sent_records(getattr(result, "sent_records", None))

    messages = build_role_messages(queue, GROUP, bot_account=BOT)
    assert [item["role"] for item in messages][-3:] == ["user", "assistant", "tool"]
    assert "3639.59" in messages[-2]["tool_calls"][0]["function"]["arguments"]
