"""通过轮询入口验证评论/私信发送重试上限及旧状态兼容。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from neobot_app.bilibili.comment_monitor import BilibiliCommentMonitor
from neobot_app.bilibili.private_monitor import BilibiliPrivateMonitor
from neobot_app.config.schemas.bot_parts.integrations import Bilibili


@pytest.fixture(params=["comment", "private"])
def monitor_case(request, tmp_path):
    send = AsyncMock(return_value=False)
    generate = AsyncMock(return_value="回复")
    engine = SimpleNamespace(
        available=True,
        generate_comment_reply=generate,
        generate_private_reply=generate,
    )
    client = SimpleNamespace(
        my_uid=999,
        send_comment_reply=send,
        send_message=send,
        get_reply_feed=AsyncMock(return_value=[{
            "id": 1,
            "user": {"mid": 55},
            "item": {"subject_id": 10, "source_id": 100, "message": "你好"},
        }]),
        get_sessions=AsyncMock(return_value=[{"talker_id": 55}]),
        get_messages=AsyncMock(return_value=[{
            "sender_uid": 55, "text": "你好", "timestamp": 100, "msg_key": "message-1",
        }]),
    )
    if request.param == "comment":
        monitor_type = BilibiliCommentMonitor
        key = "10:100"
        filename = "comment_replies.json"
    else:
        monitor_type = BilibiliPrivateMonitor
        key = "message-1"
        filename = "private_replies.json"
    monitor = monitor_type(
        client, engine, enabled=True, data_dir=tmp_path, reply_cooldown_seconds=0,
    )
    return SimpleNamespace(
        monitor=monitor,
        monitor_type=monitor_type,
        client=client,
        engine=engine,
        send=send,
        generate=generate,
        key=key,
        path=tmp_path / "bilibili" / filename,
        data_dir=tmp_path,
    )


async def test_failure_counts_and_terminal_state_survive_restart(monitor_case):
    case = monitor_case
    for _ in range(2):
        assert await case.monitor.poll_once() == 0
    state = json.loads(case.path.read_text(encoding="utf-8"))
    assert state["send_failures"] == {case.key: 2}

    restarted = case.monitor_type(
        case.client, case.engine, enabled=True, data_dir=case.data_dir,
    )
    assert await restarted.poll_once() == 0
    assert case.send.await_count == 3
    assert restarted.status()["unreplyable"] == 1

    restarted = case.monitor_type(
        case.client, case.engine, enabled=True, data_dir=case.data_dir,
    )
    for _ in range(4):
        assert await restarted.poll_once() == 0
    assert case.send.await_count == 3
    assert case.generate.await_count == 3


async def test_generation_and_send_exceptions_preserve_failure_count(monitor_case):
    case = monitor_case
    assert await case.monitor.poll_once() == 0
    for _ in range(4):
        case.generate.side_effect = TimeoutError("model timeout")
        assert await case.monitor.poll_once() == 0
    case.generate.side_effect = None
    case.send.side_effect = TimeoutError("send timeout")
    for _ in range(4):
        assert await case.monitor.poll_once() == 0
    assert case.monitor._send_retries.failures == {case.key: 1}
    assert case.monitor.status()["unreplyable"] == 0
    case.send.side_effect = None
    assert await case.monitor.poll_once() == 0
    assert case.monitor._send_retries.failures == {case.key: 2}
    assert await case.monitor.poll_once() == 0
    assert case.monitor.status()["unreplyable"] == 1


@pytest.mark.parametrize("result", ["成功", None])
async def test_success_or_skip_clears_send_failures(monitor_case, result):
    case = monitor_case
    assert await case.monitor.poll_once() == 0
    case.generate.return_value = result
    case.send.return_value = True
    assert await case.monitor.poll_once() == int(result is not None)
    state = json.loads(case.path.read_text(encoding="utf-8"))
    assert state["send_failures"] == {}
    assert state["unreplyable"] == []
    assert case.key in state["processed"]


async def test_legacy_processed_state_is_accepted(monitor_case):
    case = monitor_case
    case.path.parent.mkdir(parents=True, exist_ok=True)
    case.path.write_text(json.dumps({"version": 1, "processed": [case.key]}), encoding="utf-8")
    monitor = case.monitor_type(
        case.client, case.engine, enabled=True, data_dir=case.data_dir,
    )
    assert await monitor.poll_once() == 0
    case.send.assert_not_awaited()
    assert monitor._send_retries.limit == 3


async def test_custom_limit_from_config(monitor_case):
    case = monitor_case
    config = SimpleNamespace(bilibili=SimpleNamespace(max_send_failures=2))
    monitor = case.monitor_type.from_config(case.client, case.engine, config, enabled=True)
    for _ in range(4):
        assert await monitor.poll_once() == 0
    assert case.send.await_count == 2
    assert monitor.status()["unreplyable"] == 1
    assert Bilibili().max_send_failures == 3


async def test_cancellation_does_not_consume_send_attempt(monitor_case):
    case = monitor_case
    case.send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await case.monitor.poll_once()
    assert case.monitor._send_retries.failures == {}
    assert case.monitor.status()["unreplyable"] == 0
    case.send.side_effect = None
    case.send.return_value = True
    assert await case.monitor.poll_once() == 1


async def test_new_message_has_independent_budget(monitor_case):
    case = monitor_case
    assert await case.monitor.poll_once() == 0
    assert await case.monitor.poll_once() == 0
    case.client.get_reply_feed.return_value.append({
        "id": 2,
        "user": {"mid": 55},
        "item": {"subject_id": 10, "source_id": 101, "message": "新问题"},
    })
    case.client.get_messages.return_value.append({
        "sender_uid": 55, "text": "新问题", "timestamp": 101, "msg_key": "message-2",
    })
    assert await case.monitor.poll_once() == 0
    assert case.monitor.status()["unreplyable"] == 1
    case.send.return_value = True
    assert await case.monitor.poll_once() == 1
    assert await case.monitor.poll_once() == 0
