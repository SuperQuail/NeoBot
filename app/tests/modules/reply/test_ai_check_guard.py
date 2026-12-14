"""An AI-review turn cannot become a sent reply without a structured decision."""

from __future__ import annotations

import asyncio
import json
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from neobot_app.message.queue import MessageQueue
from neobot_app.prompt.store import TEMPLATES_DIR
from neobot_app.reply.event import ReplyState
from neobot_app.reply.tools import ReplyToolExecutor

from .test_orchestrator import (
    _FakeBot,
    _FakeChat,
    _ScriptedProvider,
    _make_decision,
    _make_group_message,
    _make_orchestrator,
    _make_private_message,
)


def test_default_prompts_require_a_real_cancel_tool_call():
    prompts = tomllib.loads((TEMPLATES_DIR / "prompts.toml").read_text(encoding="utf-8"))
    # 规则在 [qq_chat]，取消/引用的写法说明在共享回复样例里
    text = prompts["qq_chat"]["template"] + prompts["qq_chat_examples"]["template"]
    assert "取消本轮回复必须直接调用 cancel 工具" in text
    assert "讨论或引用这个词不等于调用工具" in text
    assert "所有对外发言都必须通过工具调用" in text
    assert "没有调用发送工具就直接输出的正文不会被发送" in text


def test_qq_default_prompts_do_not_allow_direct_output():
    """QQ 回复相关默认文案不允许“先输出正文再补工具”的模糊表述。"""
    prompts = tomllib.loads((TEMPLATES_DIR / "prompts.toml").read_text(encoding="utf-8"))
    fallback = tomllib.loads((TEMPLATES_DIR / "fallback.toml").read_text(encoding="utf-8"))
    text = "\n".join(
        [prompts[name]["template"] for name in (
            "qq_chat", "qq_chat_examples", "group_chat", "friend_chat", "friend_chat_hint",
            "reply_tool_contract", "no_tool_call_reminder", "silent_nudge",
        )]
        + [fallback[name]["template"] for name in ("reply_tool_contract", "friend_chat_hint")]
    )

    assert "你可以先告诉对方" not in text
    assert "正常回复对方的消息" not in text
    assert "本轮会被记为失败" not in text
    assert "没有调用发送工具就直接输出的正文不会被发送" in text
    assert "必须先调用 send_reply 回复" in text
    assert "content 留空" in text


def test_send_reply_definition_declares_the_only_outlet():
    executor = ReplyToolExecutor(send_reply_handler=AsyncMock(return_value=True))
    definition = next(
        item
        for item in executor.definitions()
        if item["function"]["name"] == "send_reply"
    )

    assert "唯一出口" in definition["function"]["description"]
    assert "判为失败" not in definition["function"]["description"]


def tool_response(name, args):
    return {"content": "", "tool_calls": [{
        "id": "decision", "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }]}


async def run_script(monkeypatch, responses, *, full_check=True, kind="group", extras=None):
    chat = _FakeChat()
    chat.ai_reply_check = full_check
    chat.ai_reply_check_lightweight = not full_check
    chat.group_chat_reply_lifespan = 0
    chat.sentence_cooldown_seconds = 0
    chat.private_chat_sentence_cooldown_seconds = 0
    provider = _ScriptedProvider(responses)
    orch = _make_orchestrator(provider=provider, config=SimpleNamespace(chat=chat, bot=_FakeBot()))
    sent = AsyncMock(return_value={"message_id": 1})
    monkeypatch.setattr(orch._adapter, "send", sent)
    # No real storage/network/model; the sender and agent loop remain real.
    monkeypatch.setattr(orch._sender, "persist_self_sent_message", AsyncMock())
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    monkeypatch.setattr(orch, "_suspend_group_chat", AsyncMock(return_value=([], None, None)))
    stages, runtime_stages = [], []

    def _record_debug(stage, event, **extra):
        stages.append(stage)
        if extras is not None:
            extras.append((stage, extra))

    monkeypatch.setattr(orch, "_record_debug", _record_debug)

    async def observe(envelope):
        runtime_stages.append(envelope.stage)
        return envelope

    monkeypatch.setattr(orch._debug_helper, "_runtime_events", SimpleNamespace(dispatch_envelope=observe))
    queue = MessageQueue()
    event = orch.start_reply(
        message=_make_group_message() if kind == "group" else _make_private_message(),
        queue=queue, queue_key="888888" if kind == "group" else "10001", decision=_make_decision(),
    )
    assert event is not None
    try:
        await asyncio.wait_for(asyncio.gather(*tuple(orch._tasks)), timeout=5)
    finally:
        await orch.shutdown()
    return event, provider, sent, stages, runtime_stages, queue


@pytest.mark.parametrize("full_check", [True, False])
async def test_plain_prose_without_tool_is_cancelled_and_never_sent(monkeypatch, full_check):
    """没有 tool_calls 的正文不发送；已发过 reminder，最终取消而不是记错误。"""
    draft = "你好" if full_check else "很长的待审草稿" * 100
    extras: list = []
    event, provider, sent, stages, runtime_stages, queue = await run_script(
        monkeypatch,
        [{"content": draft, "tool_calls": []}, {"content": draft, "tool_calls": []}],
        full_check=full_check,
        extras=extras,
    )
    assert len(provider.calls) == 2
    assert "no_tool_call_reminder" in stages
    assert event.state is ReplyState.CANCELLED
    assert event.completed_at is not None
    assert event.error is None
    assert event.generated_text == ""
    assert event.send_response is None
    sent.assert_not_awaited()
    assert "unsent_prose_detected" in stages
    audit = dict(extras)["unsent_prose_detected"]
    assert audit["reply_text"] == draft
    assert "reply.cancel" in runtime_stages and "reply.complete" not in runtime_stages
    assert not queue.entries("888888")


@pytest.mark.parametrize("full_check", [True, False])
@pytest.mark.parametrize("review", ["或者就这句？简短自然", "cancel", ""])
async def test_review_without_tool_is_cancelled_and_never_sends_draft(monkeypatch, full_check, review):
    draft = "你好" if full_check else "很长的待审草稿" * 100
    first = tool_response("send_reply", {"text": draft})
    event, provider, sent, stages, runtime_stages, queue = await run_script(
        monkeypatch,
        [first, {"content": review, "tool_calls": []}, {"content": review, "tool_calls": []}],
        full_check=full_check,
    )
    assert len(provider.calls) == 3
    assert "no_tool_call_reminder" in stages
    assert event.state is ReplyState.CANCELLED
    assert event.completed_at is not None
    assert event.error is None
    assert event.generated_text == ""
    assert event.send_response is None
    sent.assert_not_awaited()
    assert "unsent_prose_detected" in stages
    assert "reply.cancel" in runtime_stages and "reply.complete" not in runtime_stages
    assert not queue.entries("888888")


@pytest.mark.parametrize("kind", ["group", "private"])
@pytest.mark.parametrize("decision", ["send_reply", "cancel"])
async def test_structured_review_decisions_still_work(monkeypatch, kind, decision):
    args = {"text": "确认后的正文", "segments": ["确认后的正文"]} if decision == "send_reply" else {"reason": "无需参与"}
    event, provider, sent, stages, _, _ = await run_script(monkeypatch, [
        tool_response("send_reply", {"text": "待审草稿"}), tool_response(decision, args),
    ], kind=kind)
    expected_calls = 3 if decision == "send_reply" else 2
    assert len(provider.calls) == expected_calls
    assert stages.count("unsent_prose_detected") <= 1
    if decision == "cancel":
        assert event.state is ReplyState.CANCELLED
        sent.assert_not_awaited()
    else:
        assert event.state is ReplyState.COMPLETED
        sent.assert_awaited_once()
        assert sent.await_args.args[1] == [{"type": "text", "data": {"text": "确认后的正文"}}]


@pytest.mark.parametrize("kind", ["group", "private"])
async def test_bare_cancel_in_plain_model_output_is_not_claimed_sent(monkeypatch, kind):
    event, provider, sent, stages, runtime_stages, _ = await run_script(
        monkeypatch,
        [{"content": "cancel", "tool_calls": []}, {"content": "cancel", "tool_calls": []}],
        full_check=False,
        kind=kind,
    )
    assert len(provider.calls) == 2
    assert "no_tool_call_reminder" in stages
    sent.assert_not_awaited()
    assert event.state is ReplyState.CANCELLED
    assert event.send_response is None
    assert event.error is None
    assert "unsent_prose_detected" in stages
    assert "reply.cancel" in runtime_stages and "reply.complete" not in runtime_stages


@pytest.mark.parametrize("text,segments", [
    ("cancel，是什么意思", ["cancel", "是什么意思"]),
    ("我选择\ncancel", ["我选择", "cancel"]),
])
async def test_orchestrator_forwards_verified_preview_to_real_sender(monkeypatch, text, segments):
    first = tool_response("send_reply", {"text": text})
    approved = tool_response("send_reply", {"text": text, "segments": segments})
    event, provider, sent, _, _, _ = await run_script(monkeypatch, [first, approved])
    assert event.state is ReplyState.COMPLETED
    assert len(provider.calls) == 3
    preview_text = "\n".join(str(message.get("content", "")) for message in provider.calls[1][0])
    assert "切分结果：" in preview_text
    assert all(f"{index}. {part}" in preview_text for index, part in enumerate(segments, 1))
    wire = [part["data"]["text"] for call in sent.await_args_list for part in call.args[1] if part["type"] == "text"]
    assert wire == segments


async def test_tool_review_is_a_tool_result_without_hidden_state():
    """审核只体现在工具返回值里；执行器不再持有待审标志。"""
    send = AsyncMock(return_value=False)
    cancel = AsyncMock()
    executor = ReplyToolExecutor(send_reply_handler=send, cancel_handler=cancel, ai_reply_check=True)
    assert not hasattr(executor, "ai_check_pending")
    review = json.loads(await executor.execute("send_reply", {"text": "你好"}))
    assert review["status"] == "review_required"
    assert review["original_text"] == "你好"
    assert review["fallback_used"] is False
    assert "暂未发送" in review["next"]
    send.assert_not_awaited()
    # 带 segments 才真正发送；发送失败仍返回错误而不是再次进入审核。
    result = await executor.execute("send_reply", {"text": "你好", "segments": ["你好"]})
    assert result.startswith("错误：")
    send.return_value = True
    delivered = json.loads(await executor.execute("send_reply", {"text": "你好", "segments": ["你好"]}))
    assert delivered["ok"] is True
    # 取消不需要清理任何隐式状态。
    await executor.execute("cancel", {})
    cancel.assert_awaited_once()
