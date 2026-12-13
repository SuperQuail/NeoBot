"""Text-only candidates and selected-image review through the real reply pipeline."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from neobot_app.message.queue import MessageQueue
from neobot_app.reply.tools import ReplyToolExecutor
from neobot_app.skills.base import SkillManager
from neobot_app.skills.image_context_skill import ImageContextResult, ImageContextSkill
from .test_tool_result_compression import (
    _Config,
    _ScriptedProvider,
    _make_decision,
    _make_orchestrator,
    _make_private_message,
    _tool_call,
    _wait_until_idle,
)


@pytest.fixture
def emojis(tmp_path):
    entries = {}
    for number, color in ((1, "red"), (2, "blue")):
        path = tmp_path / f"{number}.png"
        Image.new("RGB", (12, 12), color).save(path)
        entries[number] = SimpleNamespace(
            file_path=path,
            file_name=path.name,
            analysis_text=f"{color} 开心表情",
            is_favorite=number == 1,
            use_count=0,
        )
    return SimpleNamespace(
        emoji_count=len(entries),
        get_entry=entries.get,
        pick_context_candidates=lambda **kwargs: list(entries.items()),
        record_candidate_round=AsyncMock(),
        record_usage=AsyncMock(),
        build_list_text=lambda **kwargs: "#1 red 开心表情\n#2 blue 开心表情",
        search_entries=lambda keyword: list(entries.items()),
    )


def _response(*calls):
    return {"role": "assistant", "content": "", "tool_calls": list(calls)}


def _image_parts(messages):
    return [
        part
        for message in messages
        if isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == "image_url"
    ]


async def _pipeline(monkeypatch, emojis, responses, *, native=True, skills=False):
    provider = _ScriptedProvider(responses)
    provider.native_vision = native
    config = _Config()
    config.chat = type("Chat", (type(config.chat),), {"random_sticker_probability": 1.0})()
    orch = _make_orchestrator(provider=provider, config=config)
    orch._emoji_service = emojis
    orch._sender._emoji_service = emojis
    orch._sender._file_server = SimpleNamespace(_enabled=False)
    sends = AsyncMock(return_value={"status": "ok", "message_id": 2001})
    orch._adapter.send = sends
    if skills:
        manager = SkillManager()
        manager.register(ImageContextSkill(emoji_service=emojis))
        orch._skill_manager = manager
    monkeypatch.setattr(orch, "_suspend_private_chat", AsyncMock(return_value=([], None)))
    monkeypatch.setattr(orch, "_get_private_chat_max_tokens", lambda: 7000)
    monkeypatch.setattr(orch, "_get_native_vision_total_image_threshold", lambda: 10)
    try:
        event = orch.start_reply(
            message=_make_private_message(),
            queue=MessageQueue(),
            queue_key="123456",
            decision=_make_decision(),
        )
        await _wait_until_idle(orch)
        assert event.error is None
        return provider, sends
    finally:
        await orch.shutdown()


@pytest.mark.parametrize(
    "tool,args",
    [
        ("inspect_emoji", {"emoji_number": 2}),
        ("image_context__add_image", {"emoji_id": 2}),
        ("image_context__add_image", {"source": "emoji:2"}),
    ],
)
async def test_pipeline_selects_then_sees_one_image_before_sending(monkeypatch, emojis, tool, args):
    provider, sends = await _pipeline(
        monkeypatch,
        emojis,
        [
            _response(_tool_call("early", "send_reply", {"text": "不能提前发", "emoji_numbers": [2]})),
            _response(
                _tool_call("inspect", tool, args),
                _tool_call("same-batch", "send_reply", {"images": [2]}),
            ),
            _response(_tool_call("confirmed", "send_reply", {"images": [2]})),
        ],
        skills=tool.startswith("image_context"),
    )
    first = provider.calls[0][0]
    assert not _image_parts(first)
    candidate = next(m["content"] for m in first if "[表情包选择]" in str(m.get("content")))
    assert "编号 1（爱用）：red 开心表情" in candidate
    assert "编号 2：blue 开心表情" in candidate
    assert "inspect_emoji" in candidate
    assert not _image_parts(provider.calls[1][0])
    reviewed_request = provider.calls[2][0]
    assert len(_image_parts(reviewed_request)) == 1
    assert "表情包编号 2" in str(reviewed_request[-1]) or '"emoji_number": 2' in str(reviewed_request[-1])
    receipts = {m["tool_call_id"]: m["content"] for m in reviewed_request if m.get("role") == "tool"}
    assert "尚未查看" in receipts["early"]
    assert "尚未查看" in receipts["same-batch"]
    assert "data:image/" not in receipts["inspect"]
    assert sends.await_count == 1
    assert sends.await_args.args[1][0]["data"]["local_path"] == str(emojis.get_entry(2).file_path)
    emojis.record_candidate_round.assert_awaited_once_with([1, 2])
    emojis.record_usage.assert_awaited_once_with(2)


async def test_pipeline_may_reject_preview_and_reply_with_text(monkeypatch, emojis):
    provider, sends = await _pipeline(
        monkeypatch,
        emojis,
        [
            _response(_tool_call("inspect", "inspect_emoji", {"emoji_number": 1})),
            _response(_tool_call("text", "send_reply", {"text": "这次不发表情包"})),
        ],
    )
    assert len(_image_parts(provider.calls[1][0])) == 1
    assert sends.await_count == 1
    assert sends.await_args.args[1][0]["type"] == "text"
    emojis.record_usage.assert_not_awaited()


async def test_nonvisual_pipeline_keeps_text_candidates_and_sends_without_images_in_context(monkeypatch, emojis):
    provider, sends = await _pipeline(
        monkeypatch,
        emojis,
        [
            _response(_tool_call("inspect", "inspect_emoji", {"emoji_number": 2})),
            _response(_tool_call("send", "send_reply", {"emoji_numbers": [2]})),
        ],
        native=False,
    )
    assert all(not _image_parts(messages) for messages, _ in provider.calls)
    assert "编号 2：blue 开心表情" in str(provider.calls[0][0])
    receipt = next(m["content"] for m in provider.calls[1][0] if m.get("tool_call_id") == "inspect")
    assert json.loads(receipt)["visual_review"] is False
    assert "图片未加载" in receipt
    assert sends.await_count == 1
    emojis.record_candidate_round.assert_awaited_once_with([1, 2])


async def test_candidate_injection_never_reads_image_files(monkeypatch, emojis):
    from pathlib import Path

    def forbidden(*args, **kwargs):
        raise AssertionError("candidate injection read an image")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    provider, sends = await _pipeline(
        monkeypatch,
        emojis,
        [
            _response(_tool_call("text", "send_reply", {"text": "纯文本回复"})),
        ],
    )
    assert "编号 2：blue 开心表情" in str(provider.calls[0][0])
    assert not _image_parts(provider.calls[0][0])
    assert sends.await_count == 1


@pytest.mark.parametrize("bad", [None, True, 0, -1, "bad", [], 1.2])
async def test_inspect_validates_number(emojis, bad):
    executor = ReplyToolExecutor(emoji_service=emojis)
    assert "错误" in await executor.execute("inspect_emoji", {"emoji_number": bad})


async def test_missing_or_corrupt_image_never_authorizes_send(emojis):
    sends = AsyncMock()
    executor = ReplyToolExecutor(
        emoji_service=emojis,
        send_reply_handler=sends,
        native_vision_provider=SimpleNamespace(native_vision=True),
    )
    for raw in (b"corrupt", None):
        path = emojis.get_entry(1).file_path
        if raw is None:
            path.unlink()
        else:
            path.write_bytes(raw)
        result = await executor.execute("inspect_emoji", {"emoji_number": 1})
        assert json.loads(result)["ok"] is False
        executor.note_emoji_images_added(result)
        executor.confirm_emoji_images_in_request([])
        assert "尚未查看" in await executor.execute("send_reply", {"emoji_numbers": [1]})
    sends.assert_not_awaited()


async def test_preview_is_exact_and_turn_local_with_live_nonvisual_fallback(emojis):
    provider = SimpleNamespace(native_vision=True)
    sends = AsyncMock()
    executor = ReplyToolExecutor(
        emoji_service=emojis,
        send_reply_handler=sends,
        native_vision_provider=provider,
        allowed_tools={"send_reply"},
    )
    assert "inspect_emoji" in {d["function"]["name"] for d in executor.definitions()}
    preview = await executor.execute("inspect_emoji", {"emoji_number": 1})
    executor.note_emoji_images_added(preview)
    unrelated = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "other"}}]}]
    executor.confirm_emoji_images_in_request(unrelated)
    assert "尚未查看" in await executor.execute("send_reply", {"emoji_numbers": [1]})
    request = [{"role": "user", "content": preview.image_parts}]
    executor.confirm_emoji_images_in_request(request)
    assert "尚未查看" in await executor.execute("send_reply", {"emoji_numbers": [2]})
    assert json.loads(await executor.execute("send_reply", {"emoji_numbers": [1]}))["ok"]
    other = ReplyToolExecutor(
        emoji_service=emojis,
        send_reply_handler=sends,
        native_vision_provider=provider,
    )
    assert "尚未查看" in await other.execute("send_reply", {"emoji_numbers": [1]})
    provider.native_vision = False
    assert json.loads(await other.execute("send_reply", {"images": [2]}))["ok"]


def test_failed_payload_cannot_authorize_preview():
    executor = ReplyToolExecutor()
    result = ImageContextResult(
        '{"ok":false,"images":[{"emoji_number":1}]}',
        [
            {"type": "image_url", "image_url": {"url": "bad"}},
        ],
    )
    executor.note_emoji_images_added(result)
    executor.confirm_emoji_images_in_request([{"role": "user", "content": result.image_parts}])
    assert not executor._emoji_reviewed
