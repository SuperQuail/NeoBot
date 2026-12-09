"""判词管线无法启动时，只向本次命令的玩家提示重试。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from neobot_app.message.queue import MessageQueue
from neobot_app.reply.orchestrator import ReplyOrchestrator
from neobot_app.runtime.event_pipeline import EventPipeline
from neobot_app.runtime.speaking_policy import SpeakingPolicyRegistry
from neobot_contracts.ports.speaking import SpeakingDecision
from test_minigame_plugin import BOT, USER, FakeScreenshots, build, make_message


@pytest.mark.parametrize("kind", ["group", "private"])
async def test_busy_judgment_only_notifies_the_requesting_player_when_speaking_allowed(kind, tmp_path):
    harness = await build(tmp_path, screenshots=FakeScreenshots())
    conv_id = "888" if kind == "group" else str(USER)
    policy = SpeakingPolicyRegistry()
    adapter = SimpleNamespace(core=SimpleNamespace(speaking_policy=policy))
    orchestrator = ReplyOrchestrator(adapter=adapter, prompt_builder=object())
    pending = asyncio.get_running_loop().create_future()
    orchestrator._active_pipelines[f"{kind}:{conv_id}"] = pending
    pipeline = EventPipeline(
        adapter, MessageQueue(), MessageQueue(), command_service=harness.service, reply_orchestrator=orchestrator
    )
    receive = pipeline.handle_group_message_event if kind == "group" else pipeline.handle_private_message_event
    send = AsyncMock()
    harness.service.reply_to = send

    async def deliver(text, message_id):
        message = make_message(text)
        event = {
            "post_type": "message",
            "message_type": kind,
            "user_id": USER,
            "self_id": BOT,
            "message_id": message_id,
            "message": message.message,
            "sender": {"nickname": "小明"},
        }
        if kind == "group":
            event["group_id"] = int(conv_id)
        await receive(event)

    try:
        await harness.send("/mg 成语接龙 AI对弈", kind=kind, conv=conv_id)
        await deliver("/mg 接龙 一见钟情", 101)
        send.assert_awaited_once()
        target_kind, target_id, notice = send.await_args.args
        assert (target_kind, target_id) == (kind, conv_id)
        assert str(send.await_args.kwargs["at_user_id"]) == str(USER)
        assert "重发" in notice and "未扣分" in notice

        await deliver("/mg 想玩小游戏", 102)
        send.assert_awaited_once()
        policy.register("schedule", lambda _conv: SpeakingDecision(False, "静默时段"))
        await deliver("/mg 接龙 一见钟情", 103)
        send.assert_awaited_once()
        assert await harness.plugin.service.count_records() == 0
    finally:
        pending.cancel()
        await harness.close()
