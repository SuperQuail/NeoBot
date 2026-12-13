"""插件发送进入模型上下文：自动记录、显式开关、媒体占位与手动补记。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from neobot_contracts.models import ConversationRef
from neobot_contracts.ports.logging import NullLogger
from neobot_modloader.context import RuntimePluginContext


class FakeAdapter:
    def __init__(self, status: str = "ok") -> None:
        self.status = status
        self.sent: list[tuple[object, object, dict]] = []

    async def send(self, conversation, message, **kwargs):
        self.sent.append((conversation, message, dict(kwargs)))
        return SimpleNamespace(status=self.status, data=SimpleNamespace(message_id=9))


class FakeHistory:
    def __init__(self) -> None:
        self.records: list = []

    def record(self, record) -> None:
        self.records.append(record)


class FakeMediaSender:
    async def send_image(self, adapter, conversation, *, path, proactive=False):
        return SimpleNamespace(status="ok", data=SimpleNamespace(message_id=10))

    async def send_audio(self, adapter, conversation, *, path):
        return SimpleNamespace(status="ok", data=None)


def _context(
    tmp_path: Path,
    history: FakeHistory,
    *,
    adapter: FakeAdapter | None = None,
) -> RuntimePluginContext:
    return RuntimePluginContext(
        plugin_name="demo",
        plugin_dir=Path(tmp_path),
        data_dir=Path(tmp_path) / "data",
        config={},
        logger=NullLogger(),
        adapter=adapter or FakeAdapter(),
        media_sender=FakeMediaSender(),
        history=history,
    )


async def test_send_group_records_plugin_send(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.send_group("888888", "上证 3639.59")

    assert len(history.records) == 1
    record = history.records[0]
    assert record.conversation == ConversationRef(kind="group", id="888888")
    assert record.text == "上证 3639.59"
    assert record.kind == "plugin"
    assert record.origin == "plugin:demo"
    assert record.explicit is None
    assert record.proactive is False


async def test_record_false_skips_recording(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.send_group("888888", "不记录", record=False)

    assert history.records == []


async def test_proactive_flag_is_forwarded(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.send_group("888888", "开播了", proactive=True)

    assert history.records[0].proactive is True


async def test_reply_carries_event_bot_account(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.reply(
        {"message_type": "group", "group_id": 888888, "self_id": 10001, "user_id": 2},
        "在的",
    )

    assert history.records[0].bot_account == 10001
    assert history.records[0].conversation == ConversationRef(kind="group", id="888888")


async def test_send_failure_is_not_recorded(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history, adapter=FakeAdapter(status="failed"))

    await ctx.send_group("888888", "发不出去")

    assert history.records == []


async def test_non_text_segments_render_placeholders_and_skip_at(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.send_group(
        "888888",
        [
            {"type": "at", "data": {"qq": "10001"}},
            {"type": "text", "data": {"text": "行情："}},
            {"type": "image", "data": {"file": "x.png"}},
            {"type": "face", "data": {"id": "1"}},
        ],
    )

    assert history.records[0].text == "行情：[图片][表情]"


async def test_image_and_audio_record_placeholders(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)
    path = Path(tmp_path) / "x.png"

    await ctx.send_image(ConversationRef(kind="group", id="1"), path=path)
    await ctx.send_audio(ConversationRef(kind="group", id="1"), path=path)

    assert [record.text for record in history.records] == ["[图片]", "[语音]"]


async def test_history_facade_records_manual_and_note(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)
    conversation = ConversationRef(kind="group", id="888888")

    ctx.history.record(conversation, "补记一条")
    ctx.history.note(conversation, "定时任务完成", source="plugin:demo")

    assert history.records[0].kind == "plugin"
    assert history.records[0].explicit is True
    assert history.records[0].text == "补记一条"
    assert history.records[1].kind == "note"
    assert history.records[1].origin == "plugin:demo"


async def test_reply_facade_forwards_record_flag(tmp_path):
    from neobot_modloader import Reply

    history = FakeHistory()
    ctx = _context(tmp_path, history)
    event = {"message_type": "group", "group_id": 888888, "self_id": 10001, "user_id": 2}
    reply = Reply(ctx, event)

    await reply.send("不记录", record=False)
    await reply.text("记录", record=True)

    assert [record.text for record in history.records] == ["记录"]


async def test_unknown_and_card_segments_get_placeholders(tmp_path):
    history = FakeHistory()
    ctx = _context(tmp_path, history)

    await ctx.send_group(
        "888888",
        [
            {"type": "text", "data": {"text": "卡片："}},
            {"type": "json", "data": {"data": "{}"}},
            {"type": "official_markdown", "data": {"content": "# hi"}},
            {"type": "unknown_thing", "data": {}},
        ],
    )

    assert history.records[0].text == "卡片：[卡片][Markdown][unknown_thing]"
