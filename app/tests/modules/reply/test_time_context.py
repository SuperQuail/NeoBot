"""模型可见时间上下文（参考 DSH time-context）：格式、刷新节流、经过时长与基线。

注入的是**一条 durable user 消息**（保留在历史里），三段信息缺一不可：

    Time sampled while preparing turn 1, step 1: 2026-12-14T21:30:05+08:00[Asia/Hong_Kong]
    Local time zone for this conversation: Asia/Hong_Kong. Interpret otherwise-unqualified ...
    Elapsed since the preceding model-visible message: 12m 3s.

刷新按「上次注入时间」节流（``chat.time_context_refresh_seconds``，默认 600 秒；
0 = 每次模型调用都注入），首次模型调用必注入；间隔内只追加紧凑时间戳。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import (
    GroupMessage,
    MessageSegment,
    MessageTypeEnum,
    PrivateMessage,
)

import neobot_app.reply.orchestrator_parts.agent_state as agent_state_module
import neobot_app.reply.orchestrator_parts.prompt_blocks as prompt_blocks_module
from neobot_app.message.queue import MessageQueue
from neobot_app.reply.orchestrator import ReplyOrchestrator
from neobot_app.time_context import (
    ELAPSED_BASELINE_MESSAGE,
    ELAPSED_BASELINE_STEP,
    LOCAL_TIMEZONE,
    elapsed_since,
    format_elapsed,
    format_iso_timestamp,
    time_context_values,
    time_zone_policy_line,
)
from neobot_app.willing.models import WillingDecision

#: 冻结的「现在」：2026-12-14 21:30:05 +08:00
BASE_MOMENT = datetime(2026, 12, 14, 21, 30, 5, tzinfo=LOCAL_TIMEZONE)
BASE_ISO = "2026-12-14T21:30:05+08:00[Asia/Hong_Kong]"
TIME_MARKER = "Time sampled while preparing"


# ── 桩：配置 / provider / 消息 ───────────────────────────────────────────────


class _Chat:
    """除显式字段外，所有配置属性返回 None（各 getter 落回 schema 默认值）。"""

    reply_mode = "agent"
    random_sticker_probability = 0.0

    def __getattr__(self, name: str):
        return None


class _Bot:
    nick_name = "Bot"


class _Config:
    def __init__(self, chat: _Chat) -> None:
        self.chat = chat
        self.bot = _Bot()


class _PromptBuilder:
    async def build_friend_chat_prompt(self, **kwargs):
        return "私聊提示词"

    async def build_group_chat_prompt(self, **kwargs):
        return "群聊提示词"

    async def build_group_chat_messages(self, **kwargs):
        return [{"role": "user", "content": "群聊历史消息"}]

    async def build_friend_chat_messages(self, **kwargs):
        return [{"role": "user", "content": "私聊历史消息"}]


class _Adapter:
    async def send(self, conversation_ref, payload, wait_response: bool = True):
        return {"status": "ok", "message_id": 2001}

    async def call_api(self, action, params):
        return {"status": "ok"}


class _Provider:
    """按脚本返回响应；可选地在下一次模型调用前推进冻结时钟。"""

    max_tokens = 10000

    def __init__(self, responses: list[dict], *, clock=None, advance: float = 0.0) -> None:
        self._responses = list(responses)
        self._clock = clock
        self._advance = advance
        self.calls: list[tuple[list, object]] = []

    async def chat(self, messages, tools=None):
        self.calls.append((list(messages), tools))
        if self._clock is not None and self._advance:
            self._clock.advance(self._advance)
        if not self._responses:
            return {"content": "", "tool_calls": []}
        return self._responses.pop(0)

    async def close(self):
        pass


def _private_message(message_id: int = 1, text: str = "你好") -> PrivateMessage:
    return PrivateMessage(
        message_type=MessageTypeEnum.private,
        message_id=message_id,
        user_id=10001,
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
        sender=PostMessageMessagesender(user_id=10001, nickname="用户1"),
    )


def _group_message(message_id: int = 1) -> GroupMessage:
    return GroupMessage(
        message_type=MessageTypeEnum.group,
        message_id=message_id,
        user_id=10001,
        message=[MessageSegment(type="text", data={"text": "群消息"})],
        raw_message="群消息",
        group_id=888888,
        sender=PostMessageMessagesender(user_id=10001, nickname="用户1"),
    )


def _decision() -> WillingDecision:
    return WillingDecision(
        manager_name="test", probability=1.0, should_reply=True, reasons=("测试触发",)
    )


def _send_reply(text: str) -> dict:
    return {
        "content": "",
        "tool_calls": [
            {
                "id": "call-send-reply",
                "type": "function",
                "function": {"name": "send_reply", "arguments": json.dumps({"text": text})},
            }
        ],
    }


def _poke_call(call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "poke_user", "arguments": json.dumps({"target_qq": 10002})},
    }


def _orchestrator(provider, *, chat: _Chat | None = None) -> ReplyOrchestrator:
    return ReplyOrchestrator(
        adapter=_Adapter(),
        prompt_builder=_PromptBuilder(),
        provider=provider,
        config=_Config(chat or _Chat()),
    )


class _Clock:
    """可控墙钟：时间上下文的取值全部走 ``epoch_seconds()``。"""

    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> float:
        return self.moment.timestamp()

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    frozen = _Clock(BASE_MOMENT)
    # 时间上下文的「现在」只有这两个入口（取值在 prompt_blocks，消息基线在 agent_state）
    monkeypatch.setattr(prompt_blocks_module, "epoch_seconds", frozen)
    monkeypatch.setattr(agent_state_module, "epoch_seconds", frozen)
    return frozen


async def _wait_until_idle(orch: ReplyOrchestrator) -> None:
    for _ in range(200):
        if not orch._active_pipelines:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("reply pipeline did not finish")


async def _run(orch, queue: MessageQueue, *, queue_key: str, message) -> None:
    event = orch.start_reply(
        message=message, queue=queue, queue_key=queue_key, decision=_decision()
    )
    assert event is not None
    await _wait_until_idle(orch)
    await orch.shutdown()


def _time_blocks(request: list) -> list[str]:
    """请求里的全部 ``<当前时间>`` 块（顺序即历史顺序）。"""
    return [
        str(message.get("content"))
        for message in request
        if "<当前时间>" in str(message.get("content"))
    ]


def _last_time_block(request: list) -> str:
    return _time_blocks(request)[-1]


def _is_full(text: str) -> bool:
    return TIME_MARKER in text


def _no_suspend(*_args, **_kwargs):
    return ([], None)


# ── 首次注入：ISO 时刻 + 时区说明 + 经过时长（基线 = 上一条消息） ──────────────


async def test_first_model_call_injects_full_time_context(monkeypatch, clock):
    provider = _Provider([_send_reply("好了")])
    orch = _orchestrator(provider)
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    # 上一条模型可见消息发生在 12 分 3 秒前
    queue.push(
        "123456",
        _private_message(message_id=1, text="上一条"),
        occurred_at=int(clock() - 723),
    )

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    first_request = provider.calls[0][0]
    block = _last_time_block(first_request)
    assert f"{TIME_MARKER} turn 1, step 1: {BASE_ISO}" in block
    assert (
        "Local time zone for this conversation: Asia/Hong_Kong. "
        "Interpret otherwise-unqualified dates and times in this zone." in block
    )
    assert "Elapsed since the preceding model-visible message: 12m 3s." in block
    # 中文语义（农历 / 星期）仍保留在时间上下文里
    assert "现在的时间是" in block and "农历日期是" in block
    # 时间块是本次请求的最后一条消息
    assert first_request[-1] is next(
        message for message in reversed(first_request) if "<当前时间>" in str(message.get("content"))
    )


async def test_elapsed_is_unavailable_without_any_baseline(monkeypatch, clock):
    """没有任何模型可见消息 Baseline（空队列）→ 经过时长写 unavailable。"""
    provider = _Provider([_send_reply("好了")])
    orch = _orchestrator(provider)
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))

    await _run(orch, MessageQueue(), queue_key="123456", message=_private_message())

    block = _last_time_block(provider.calls[0][0])
    assert "Elapsed since the preceding model-visible message: unavailable." in block


async def test_time_zone_unavailable_is_stated_explicitly(monkeypatch, clock):
    """拿不到时区名时写 unavailable 并要求澄清，ISO 方括号里退回 UTC 偏移名。"""
    import neobot_app.time_context as time_context_module

    monkeypatch.setattr(time_context_module, "time_zone_name", lambda moment=None: None)
    provider = _Provider([_send_reply("好了")])
    orch = _orchestrator(provider)
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    queue.push("123456", _private_message(message_id=1), occurred_at=int(clock()))

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    block = _last_time_block(provider.calls[0][0])
    assert (
        "Local time zone for this conversation: unavailable. "
        "Ask the user to clarify otherwise-unqualified dates and times." in block
    )
    assert "2026-12-14T21:30:05+08:00[UTC+08:00]" in block


# ── 刷新节流 ────────────────────────────────────────────────────────────────


async def test_time_context_not_reinjected_within_refresh_interval(monkeypatch, clock):
    """刷新间隔内（默认 600 秒）不重复注入完整时间上下文，只追加紧凑时间戳。"""
    provider = _Provider(
        [
            {"content": "", "tool_calls": [_poke_call("p0")]},
            {"content": "", "tool_calls": [_poke_call("p1")]},
            _send_reply("好了"),
        ]
    )
    orch = _orchestrator(provider)
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    queue.push("123456", _private_message(message_id=1), occurred_at=int(clock()))

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    for messages, _tools in provider.calls:
        # 整条管线只产生过一条完整时间上下文（历史里一直只有那一条）
        assert sum(1 for text in _time_blocks(messages) if _is_full(text)) == 1
    # 后续调用追加的是紧凑时间戳（YYYY-MM-DD HH:MM:SS），不是完整时间上下文
    for messages, _tools in provider.calls[1:]:
        last = _last_time_block(messages)
        assert re.fullmatch(
            r"<当前时间>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}</当前时间>", last
        ), last
        assert TIME_MARKER not in last


async def test_time_context_reinjected_after_refresh_interval(monkeypatch, clock):
    """超过刷新间隔后再次注入，经过时长以「上一步时间上下文」为基线。"""
    provider = _Provider(
        [
            {"content": "", "tool_calls": [_poke_call("p0")]},
            _send_reply("好了"),
        ],
        clock=clock,
        advance=700.0,
    )
    orch = _orchestrator(provider)
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    queue.push("123456", _private_message(message_id=1), occurred_at=int(clock()))

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    second = _last_time_block(provider.calls[1][0])
    assert _is_full(second), second
    # 同一回合的第 2 步：基线是上一条时间上下文（700 秒前 = 11m 40s）
    assert "Elapsed since the preceding step context: 11m 40s." in second
    assert f"{TIME_MARKER} turn 1, step 2:" in second
    assert len(_time_blocks(provider.calls[1][0])) == 2


async def test_zero_refresh_injects_on_every_model_call(monkeypatch, clock):
    """time_context_refresh_seconds = 0 → 每次模型调用都注入完整时间上下文。"""

    class _ZeroRefreshChat(_Chat):
        time_context_refresh_seconds = 0

    provider = _Provider([{"content": "", "tool_calls": [_poke_call("p0")]}, _send_reply("好了")])
    orch = _orchestrator(provider, chat=_ZeroRefreshChat())
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    queue.push("123456", _private_message(message_id=1), occurred_at=int(clock()))

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    first = _time_blocks(provider.calls[0][0])
    second = _time_blocks(provider.calls[1][0])
    assert len(first) == 1 and _is_full(first[0])
    assert len(second) == 2 and _is_full(second[-1])
    assert f"{TIME_MARKER} turn 1, step 1:" in first[0]
    assert f"{TIME_MARKER} turn 1, step 2:" in second[-1]
    assert "Elapsed since the preceding step context:" in second[-1]


async def test_clock_rollback_clamps_elapsed_to_zero(monkeypatch, clock):
    """时钟回拨（now < 基线）时经过时长钳到 0s，且不会因回拨而漏掉刷新。"""

    class _ZeroRefreshChat(_Chat):
        time_context_refresh_seconds = 0

    class _RollbackClock(_Clock):
        def advance(self, seconds: float) -> None:
            # 第二次模型调用前把墙钟往回拨 30 分钟
            self.moment -= timedelta(seconds=1800)

    frozen = _RollbackClock(BASE_MOMENT)
    monkeypatch.setattr(prompt_blocks_module, "epoch_seconds", frozen)
    monkeypatch.setattr(agent_state_module, "epoch_seconds", frozen)

    provider = _Provider(
        [{"content": "", "tool_calls": [_poke_call("p0")]}, _send_reply("好了")],
        clock=frozen,
        advance=1.0,
    )
    orch = _orchestrator(provider, chat=_ZeroRefreshChat())
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    queue = MessageQueue()
    queue.push("123456", _private_message(message_id=1), occurred_at=int(frozen()))

    await _run(orch, queue, queue_key="123456", message=_private_message(message_id=2))

    second = _last_time_block(provider.calls[1][0])
    assert "Elapsed since the preceding step context: 0s." in second, second


# ── 跨挂起恢复：状态在管线内保持，基线换成新消息时间 ─────────────────────────


async def test_time_context_persists_across_group_suspend_resume(monkeypatch, clock):
    """挂起恢复后回合号 +1、步号归 1；基线换成恢复时给模型的新消息。"""

    class _ZeroRefreshChat(_Chat):
        time_context_refresh_seconds = 0

    provider = _Provider(
        [
            _send_reply("回复1"),
            {"content": "", "tool_calls": []},
            _send_reply("回复2"),
            {"content": "", "tool_calls": []},
        ]
    )
    orch = _orchestrator(provider, chat=_ZeroRefreshChat())
    queue = MessageQueue()
    queue.push("888888", _group_message(message_id=1), occurred_at=int(clock()))
    suspends = 0

    async def _suspend(source, snapshot, queue_key):
        nonlocal suspends
        suspends += 1
        if suspends > 1:
            return [], None, None  # 第 2 次挂起静默超时 → 管线结束
        # 挂起期间静默 5 分钟后收到后台通知
        clock.advance(300.0)
        return [], "后台通知", None

    monkeypatch.setattr(orch, "_suspend_group_chat", _suspend)

    await _run(orch, queue, queue_key="888888", message=_group_message(message_id=3))

    # 第 1 回合 2 次模型调用，挂起恢复后的第 2 回合从第 3 次调用开始
    assert len(provider.calls) == 4, provider.calls
    block = _last_time_block(provider.calls[2][0])
    assert f"{TIME_MARKER} turn 2, step 1:" in block, block
    # 基线条换成了刚注入的后台通知（同一时刻 → 0s）
    assert "Elapsed since the preceding model-visible message: 0s." in block, block


# ── 纯函数 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0s"),
        (-30, "0s"),
        (45, "45s"),
        (723, "12m 3s"),
        (3661, "1h 1m 1s"),
        (90061, "1d 1h 1m 1s"),
    ],
)
def test_format_elapsed(seconds: float, expected: str):
    assert format_elapsed(seconds) == expected


def test_elapsed_since_clamps_negative_and_handles_missing_baseline():
    assert elapsed_since(None) is None
    assert elapsed_since(1_000.0, 1_000.0) == 0.0
    assert elapsed_since(1_000.0, 1_723.0) == 723.0
    assert elapsed_since(1_000.0, 500.0) == 0.0  # 时钟回拨


def test_format_iso_timestamp_carries_offset_and_iana_zone():
    assert format_iso_timestamp(BASE_MOMENT) == BASE_ISO


def test_time_zone_policy_line_with_and_without_zone(monkeypatch):
    import neobot_app.time_context as time_context_module

    assert time_zone_policy_line(BASE_MOMENT) == (
        "Local time zone for this conversation: Asia/Hong_Kong. "
        "Interpret otherwise-unqualified dates and times in this zone."
    )

    monkeypatch.setattr(time_context_module, "time_zone_name", lambda moment=None: None)
    assert time_zone_policy_line(BASE_MOMENT) == (
        "Local time zone for this conversation: unavailable. "
        "Ask the user to clarify otherwise-unqualified dates and times."
    )
    # 没有 IANA 名时方括号里放 UTC 偏移名，绝不空着
    assert format_iso_timestamp(BASE_MOMENT) == "2026-12-14T21:30:05+08:00[UTC+08:00]"


def test_time_context_values_cover_all_template_placeholders():
    values = time_context_values(
        turn=2, step=3, elapsed_seconds=723.0, elapsed_baseline=ELAPSED_BASELINE_STEP,
        moment=BASE_MOMENT,
    )

    assert values["time_turn"] == "2"
    assert values["time_step"] == "3"
    assert values["time_iso"] == BASE_ISO
    assert values["time_zone"] == "Asia/Hong_Kong"
    assert values["time_elapsed"] == "12m 3s"
    assert values["time_elapsed_baseline"] == "step context"
    # 旧的中文占位符仍然齐全（模板可继续引用农历 / 星期）
    assert values["current_datetime"] == "2026-12-14 21:30:05"
    assert "农历日期是" in values["current_time"]

    unavailable = time_context_values(
        turn=1, step=1, elapsed_seconds=None, moment=BASE_MOMENT
    )
    assert unavailable["time_elapsed"] == "unavailable"
    assert unavailable["time_elapsed_baseline"] == ELAPSED_BASELINE_MESSAGE
