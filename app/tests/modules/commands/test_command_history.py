"""CommandService 命令回复写入模型上下文：来源、账号、成功门禁。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from neobot_contracts.models import ConversationRef
from neobot_contracts.ports.history import SentRecord

from neobot_app.commands.model import Command
from neobot_app.commands.registry import CommandRegistry
from neobot_app.commands.service import CommandService, _PENDING_SENT_RECORDS

BOT = 88888


class FakeAdapter:
    def __init__(self, response: object) -> None:
        self.response = response
        self.sent: list[tuple[object, object]] = []

    async def send(self, conversation, segments):
        self.sent.append((conversation, segments))
        return self.response


class SpyHistory:
    def __init__(self, *, explode: bool = False) -> None:
        self.records: list = []
        self.explode = explode

    def record(self, record) -> None:
        if self.explode:
            raise RuntimeError("记录器故障")
        self.records.append(record)


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(admin_accounts=[1], sub_admin_accounts=[]),
        bot=SimpleNamespace(account=BOT, nick_name="测试机器人"),
    )


def _text_message(text: str, *, user_id: int = 1, at_qqs: list[int] | None = None):
    segments = [{"type": "text", "data": {"text": text}}]
    for qq in at_qqs or []:
        segments.append({"type": "at", "data": {"qq": str(qq)}})
    return SimpleNamespace(user_id=user_id, message=segments)


def _ok_response(message_id: int = 456) -> SimpleNamespace:
    return SimpleNamespace(status="ok", data=SimpleNamespace(message_id=message_id))


def _service(handler, *, response: object | None = None, history=None) -> CommandService:
    registry = CommandRegistry()
    registry.register(Command(name="行情", description="行情", handler=handler))
    return CommandService(
        config=_config(),
        adapter=FakeAdapter(response if response is not None else _ok_response()),
        registry=registry,
        register_builtins=False,
        sent_history=history,
    )


async def _handle(service: CommandService):
    result = await service.handle_message(
        _text_message("/行情", at_qqs=[BOT]),
        kind="group",
        queue_key="834993813",
    )
    # 真实入口管线在入站消息入队后 flush；这里模拟同一步。
    service.flush_sent_records(getattr(result, "sent_records", None))
    return result


async def test_command_result_is_recorded_as_sent_history() -> None:
    history = SpyHistory()

    async def handler(_ctx):
        return "上证综指 3639.59 +38.97 +1.08%"

    service = _service(handler, history=history)
    result = await _handle(service)

    assert result.consumed is True
    assert len(history.records) == 1
    record = history.records[0]
    assert record.kind == "command"
    assert record.origin == "command:行情"
    assert record.conversation == ConversationRef(kind="group", id="834993813")
    assert record.bot_account == BOT
    assert record.message_id == 456
    assert "3639.59" in record.text


async def test_context_reply_is_recorded_with_command_origin() -> None:
    history = SpyHistory()

    async def handler(ctx):
        await ctx.reply("直接回复")
        return None

    service = _service(handler, history=history)
    result = await _handle(service)

    assert result.consumed is True
    assert [record.text for record in history.records] == ["直接回复"]
    assert history.records[0].origin == "command:行情"


async def test_failed_send_is_not_recorded() -> None:
    history = SpyHistory()

    async def handler(_ctx):
        return "这条不会发出去"

    service = _service(
        handler,
        response=SimpleNamespace(status="failed", data=None),
        history=history,
    )
    await _handle(service)

    assert history.records == []


async def test_history_failure_does_not_break_command() -> None:
    history = SpyHistory(explode=True)

    async def handler(_ctx):
        return "结果"

    service = _service(handler, history=history)
    result = await _handle(service)

    assert result.consumed is True


async def test_records_wait_for_pipeline_flush() -> None:
    history = SpyHistory()

    async def handler(_ctx):
        return "结果"

    service = _service(handler, history=history)
    result = await service.handle_message(
        _text_message("/行情", at_qqs=[BOT]),
        kind="group",
        queue_key="834993813",
    )

    assert history.records == []
    assert len(result.sent_records) == 1
    service.flush_sent_records(result.sent_records)
    assert [record.text for record in history.records] == ["结果"]
    # 再 flush 一次是幂等的：入口管线与兜底 tick 都可能调用。
    service.flush_sent_records(result.sent_records)
    assert len(history.records) == 1


async def test_pending_records_are_flushed_when_handler_raises() -> None:
    history = SpyHistory()

    async def handler(_ctx):
        return "结果"

    service = _service(handler, history=history)

    async def boom(message, *, kind, queue_key):
        pending = _PENDING_SENT_RECORDS.get()
        assert pending is not None
        pending.records.append(
            SentRecord(
                conversation=ConversationRef(kind=kind, id=queue_key),
                text="已发出的回复",
                origin="command:行情",
            )
        )
        raise RuntimeError("命令处理异常")

    service._handle_message = boom  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await service.handle_message(
            _text_message("/行情", at_qqs=[BOT]),
            kind="group",
            queue_key="834993813",
        )

    assert [record.text for record in history.records] == ["已发出的回复"]


async def test_history_can_be_replaced_after_rebuild() -> None:
    first = SpyHistory()
    second = SpyHistory()

    async def handler(_ctx):
        return "结果"

    service = _service(handler, history=first)
    service.set_sent_history(second)
    await _handle(service)

    assert first.records == []
    assert len(second.records) == 1


async def test_command_records_join_gateway_batch_in_send_order() -> None:
    """插件钩子先发、命令后发时，共用一个批次后顺序仍是真实发送顺序。"""
    from neobot_app.message.history_recorder import SentHistoryRouter

    written: list = []
    router = SentHistoryRouter()
    router.bind(SimpleNamespace(record=written.append))

    async def handler(_ctx):
        return "命令结果"

    service = _service(handler, history=router)
    batch = router.begin_batch()
    # 模拟网关先派发插件钩子：插件回复先发出、先入批。
    router.record(
        SentRecord(
            conversation=ConversationRef(kind="group", id="834993813"),
            text="插件回复",
            origin="plugin:demo",
            kind="plugin",
            explicit=True,
        )
    )

    result = await service.handle_message(
        _text_message("/行情", at_qqs=[BOT]),
        kind="group",
        queue_key="834993813",
    )
    service.flush_sent_records(result.sent_records)
    assert written == []

    router.flush_batch(batch)
    assert [(record.kind, record.text) for record in written] == [
        ("plugin", "插件回复"),
        ("command", "命令结果"),
    ]


async def test_command_handler_reply_then_plugin_send_keeps_order() -> None:
    """命令 handler 里先 reply 再 ctx.send 时，按调用顺序入批，不能倒序。"""
    from neobot_app.message.history_recorder import SentHistoryRouter

    written: list = []
    router = SentHistoryRouter()
    router.bind(SimpleNamespace(record=written.append))
    batch = router.begin_batch()

    async def handler(ctx):
        await ctx.reply("命令先")
        router.record(
            SentRecord(
                conversation=ConversationRef(kind="group", id="834993813"),
                text="插件后",
                origin="plugin:demo",
                kind="plugin",
                explicit=True,
            )
        )
        return None

    service = _service(handler, history=router)
    result = await service.handle_message(
        _text_message("/行情", at_qqs=[BOT]),
        kind="group",
        queue_key="834993813",
    )
    service.flush_sent_records(result.sent_records)
    router.flush_batch(batch)

    assert [record.text for record in written] == ["命令先", "插件后"]
