"""SentHistoryRecorder：命令发送写入上下文的门禁、截断、脱敏与落盘。"""

from __future__ import annotations

from types import SimpleNamespace

from neobot_contracts.models import ConversationRef
from neobot_contracts.ports.history import SentRecord

from neobot_app.message.history_recorder import SentHistoryRecorder


class FakeQueue:
    """只记录 push 调用的假消息队列。"""

    def __init__(self, *, explode: bool = False) -> None:
        self.pushed: list[tuple[str, object, dict]] = []
        self.explode = explode

    def push(self, key: str, message: object, **kwargs: object) -> None:
        if self.explode:
            raise RuntimeError("队列不可用")
        self.pushed.append((key, message, dict(kwargs)))

    @property
    def last_tool_call(self):
        return self.pushed[-1][2].get("tool_call") if self.pushed else None


class FakeMessages:
    def __init__(self, saved: list) -> None:
        self._saved = saved

    async def save_message(self, message: object) -> None:
        self._saved.append(message)


class FakeUow:
    def __init__(self, saved: list) -> None:
        self.messages = FakeMessages(saved)
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self) -> None:
        self.committed = True


class FakeUowFactory:
    def __init__(self) -> None:
        self.saved: list = []
        self.last_uow: FakeUow | None = None

    def __call__(self) -> FakeUow:
        self.last_uow = FakeUow(self.saved)
        return self.last_uow


def _config(
    *,
    enabled: bool = True,
    record_commands: bool = True,
    max_chars: int = 2000,
) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(
            sent_history=SimpleNamespace(
                enabled=enabled,
                record_commands=record_commands,
                max_chars=max_chars,
            )
        ),
        bot=SimpleNamespace(account=10001, nick_name="测试机器人"),
    )


def _recorder(
    queue: FakeQueue | None = None,
    *,
    config: SimpleNamespace | None = None,
    uow_factory: FakeUowFactory | None = None,
) -> tuple[SentHistoryRecorder, FakeQueue]:
    group_queue = queue if queue is not None else FakeQueue()
    recorder = SentHistoryRecorder(
        config=config if config is not None else _config(),
        group_queue=group_queue,
        friend_queue=FakeQueue(),
        uow_factory=uow_factory,
        bot_name="测试机器人",
    )
    return recorder, group_queue


def _record(text: str = "上证 3639.59", *, kind: str = "command", message_id=None) -> SentRecord:
    return SentRecord(
        conversation=ConversationRef(kind="group", id="888888"),
        text=text,
        origin="command:A股概况",
        kind=kind,
        bot_account=10001,
        message_id=message_id,
    )


def test_record_pushes_self_sent_message_with_origin() -> None:
    recorder, queue = _recorder()
    recorder.record(_record(message_id=42))

    assert len(queue.pushed) == 1
    key, message, kwargs = queue.pushed[0]
    assert key == "888888"
    assert message.message_id < 0
    assert message.user_id == 10001 and message.self_id == 10001
    assert "上证 3639.59" in message.raw_message
    tool_call = kwargs["tool_call"]
    assert tool_call.name == "send_reply"
    assert tool_call.arguments["text"] == "上证 3639.59"
    assert tool_call.result["origin"] == "command:A股概况"
    assert tool_call.result["verified"] is True
    assert tool_call.result["message_id"] == "42"


def test_record_without_message_id_marks_unverified() -> None:
    recorder, queue = _recorder()
    recorder.record(_record())

    assert queue.last_tool_call.result["verified"] is False
    assert "message_id" not in queue.last_tool_call.result


def test_disabled_records_nothing() -> None:
    recorder, queue = _recorder(config=_config(enabled=False))
    recorder.record(_record())
    assert queue.pushed == []


def test_commands_disabled_records_nothing() -> None:
    recorder, queue = _recorder(config=_config(record_commands=False))
    recorder.record(_record())
    assert queue.pushed == []


def test_plugin_kind_is_not_recorded_in_this_version() -> None:
    recorder, queue = _recorder()
    recorder.record(_record(kind="plugin"))
    assert queue.pushed == []


def test_blank_text_is_skipped() -> None:
    recorder, queue = _recorder()
    recorder.record(_record("   \n"))
    assert queue.pushed == []


def test_truncates_to_configured_limit() -> None:
    recorder, queue = _recorder(config=_config(max_chars=200))
    recorder.record(_record("甲" * 500))

    recorded = queue.last_tool_call.arguments["text"]
    assert recorded.startswith("甲" * 200)
    assert "已截断" in recorded
    assert len(recorded) < 300


def test_max_chars_below_floor_is_clamped() -> None:
    recorder, queue = _recorder(config=_config(max_chars=10))
    recorder.record(_record("乙" * 300))

    recorded = queue.last_tool_call.arguments["text"]
    # 下限 200：配置 10 也会被夹到 200，避免把上下文切得太碎。
    assert recorded.startswith("乙" * 200)
    assert "已截断" in recorded


def test_zero_max_chars_means_no_truncation() -> None:
    recorder, queue = _recorder(config=_config(max_chars=0))
    text = "丙" * 3000
    recorder.record(_record(text))

    assert queue.last_tool_call.arguments["text"] == text


def test_negative_max_chars_falls_back_to_default() -> None:
    recorder, queue = _recorder(config=_config(max_chars=-1))
    recorder.record(_record("丁" * 3000))

    recorded = queue.last_tool_call.arguments["text"]
    assert recorded.startswith("丁" * 2000)
    assert "已截断" in recorded


def test_receipt_carries_original_text_hash() -> None:
    recorder, queue = _recorder()
    recorder.record(_record("token=sk-abcdefgh12345678 查询完成"))

    meta = queue.last_tool_call.meta
    # 落库文本已脱敏，但内部 meta 保留原始文本哈希，重启去重仍能对上；
    # meta 不参与模型可见的 tool 回执。
    assert len(meta["text_sha256"]) == 16
    assert "text_sha256" not in queue.last_tool_call.result
    assert queue.last_tool_call.arguments["text"] != "token=sk-abcdefgh12345678 查询完成"


def test_private_conversation_uses_friend_queue() -> None:
    group_queue, friend_queue = FakeQueue(), FakeQueue()
    recorder = SentHistoryRecorder(
        config=_config(),
        group_queue=group_queue,
        friend_queue=friend_queue,
        bot_name="测试机器人",
    )
    recorder.record(
        SentRecord(
            conversation=ConversationRef(kind="private", id="30001"),
            text="在的",
            origin="command:测试",
        )
    )

    assert group_queue.pushed == []
    assert [key for key, _message, _kwargs in friend_queue.pushed] == ["30001"]


def test_redacts_secrets_before_recording() -> None:
    recorder, queue = _recorder()
    recorder.record(_record("api_key=sk-abcdefgh12345678 查询完成"))

    recorded = queue.last_tool_call.arguments["text"]
    assert "sk-abcdefgh12345678" not in recorded
    assert "REDACTED" in recorded


def test_queue_failure_never_raises() -> None:
    recorder, _queue = _recorder(queue=FakeQueue(explode=True))
    # 不抛异常即为通过：写历史失败不能反噬发送路径。
    recorder.record(_record())


async def test_persists_self_sent_event_and_tool_call() -> None:
    factory = FakeUowFactory()
    recorder, queue = _recorder(uow_factory=factory)
    recorder.record(_record(message_id=7))
    await recorder.flush()

    assert len(factory.saved) == 1
    saved = factory.saved[0]
    message = queue.pushed[0][1]
    assert saved.event_id == f"self:{message.message_id}"
    assert saved.conversation == ConversationRef(kind="group", id="888888")
    assert saved.sender_id == "10001"
    assert saved.sender_name == "测试机器人"
    assert saved.text == "上证 3639.59"
    assert saved.tool_call["result"]["origin"] == "command:A股概况"


def test_without_event_loop_only_enqueues() -> None:
    factory = FakeUowFactory()
    recorder, queue = _recorder(uow_factory=factory)
    recorder.record(_record())

    assert len(queue.pushed) == 1
    assert factory.saved == []
