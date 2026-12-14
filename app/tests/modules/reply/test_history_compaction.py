"""历史总结（history compaction）在管线重建点上的行为。

覆盖：阈值触发、60/40 切分、总结 ≤ 10000 字、旧总结滚动合并、已覆盖消息不重复压缩、
队列淘汰条目被捕获并参与压缩、压缩失败回退不丢消息、重启后总结仍可用、配置关闭不压缩。

存储一律注入 ``tmp_path``（不碰真实 DATA_DIR）。
"""

from __future__ import annotations

from types import SimpleNamespace


from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment
from neobot_app.config.schemas.bot import BotConfig
from neobot_app.message.queue import MessageQueue
from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.reply.orchestrator_parts.agent_prompt import AgentPromptMixin
from neobot_app.reply.orchestrator_parts.generate import GenerateMixin
from neobot_app.runtime.compact import COMPACT_MARKER_CLOSE, COMPACT_MARKER_OPEN
from neobot_app.runtime.history_summary import HistorySummaryStore
from neobot_contracts.ports.logging import NullLogger

QUEUE_KEY = "42"
SUMMARY = "## Participants\n- 小明 / 小刚\n## Open Threads\n- (none)"


# ── 替身 ────────────────────────────────────────────────────────────


class _Provider:
    """记录请求、返回预设总结的 provider 替身。"""

    def __init__(self, content: str = SUMMARY) -> None:
        self.content = content
        self.calls: list[list[dict]] = []

    async def chat(self, messages):
        self.calls.append(messages)
        return {"role": "assistant", "content": self.content}

    @property
    def transcripts(self) -> str:
        return "\n".join(call[-1]["content"] for call in self.calls)


class _BrokenProvider:
    async def chat(self, messages):
        raise RuntimeError("provider down")


class _Stub(AgentPromptMixin):
    """只保留历史压缩与 _prepare_agent_messages 依赖的最小桩。"""

    def __init__(self, *, provider=None, store=None, config=None) -> None:
        self._config = config
        self._bot_profile = None
        self._markdown_skills = None
        self._skill_manager = None
        self._provider = provider
        self._prompt_store = None
        self._logger = NullLogger()
        self._history_summary_store_instance = store
        self.render_queue: MessageQueue | None = None
        self.debug_events: list[str] = []

    def _is_official_platform(self, event) -> bool:
        return False

    def _is_at_mentioned_event(self, event) -> bool:
        return False

    def _resolve_last_reply(self, queue, queue_key):
        return None, False

    def _get_model_response_timeout_seconds(self, event) -> float:
        return 30.0

    async def _build_role_messages(
        self,
        event,
        queue,
        queue_key,
        *,
        numbering=None,
        last_reply_message_id=None,
        all_new=False,
    ):
        self.render_queue = queue
        return [
            {"role": "user", "content": f"历史{len(queue.entries(queue_key))}条"}
        ]

    async def _build_prompt(self, event, queue, queue_key, **kwargs):
        return "system prompt"

    def _record_flow_prompt(self, *args, **kwargs):
        pass

    def _record_debug(self, name, *args, **kwargs):
        self.debug_events.append(str(name))

    def _take_unsent_marker(self, event):
        return False


# ── 构造 ────────────────────────────────────────────────────────────


def _group_message(message_id: int, text: str) -> GroupMessage:
    return GroupMessage(
        message_id=message_id,
        user_id=7,
        group_id=int(QUEUE_KEY),
        sender=PostMessageMessagesender(user_id=7, nickname="小明"),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message="",
    )


def _queue(count: int, *, max_size: int = 200, start: int = 1) -> MessageQueue:
    """压入 count 条消息（每条带唯一文本 ``msg#000N``，时间戳固定为同一时刻）。"""
    queue = MessageQueue(max_size=max_size, timestamp_interval_seconds=3600)
    for index in range(count):
        message_id = start + index
        queue.push(
            QUEUE_KEY,
            _group_message(message_id, f"msg#{message_id:04d}"),
            occurred_at=1_700_000_000,
        )
    return queue


def _config(**chat_fields) -> BotConfig:
    config = BotConfig()
    for name, value in chat_fields.items():
        setattr(config.chat, name, value)
    return config


def _event() -> ReplyEvent:
    event = ReplyEvent()
    event.state = ReplyState.BUILDING_PROMPT
    event.conversation_ref = SimpleNamespace(kind="group", id=QUEUE_KEY)
    return event


def _rendered_ids(stub: _Stub) -> list[int]:
    assert stub.render_queue is not None
    return [
        entry.message.message_id
        for entry in stub.render_queue.entries(QUEUE_KEY)
        if entry.message is not None
    ]


async def _prepare(stub: _Stub, queue: MessageQueue) -> list[dict]:
    _, _, messages, _, _, _ = await stub._prepare_agent_messages(
        _event(), queue, QUEUE_KEY
    )
    return messages


# ── 触发与切分 ──────────────────────────────────────────────────────


async def test_below_threshold_does_not_compact(tmp_path) -> None:
    """低于阈值：不压缩、不落盘、不注入总结。"""
    provider = _Provider()
    stub = _Stub(
        provider=provider,
        store=HistorySummaryStore(tmp_path),
        config=_config(history_compaction_threshold_messages=50),
    )
    queue = _queue(10)

    messages = await _prepare(stub, queue)

    assert provider.calls == []
    assert stub.render_queue is not None
    assert _rendered_ids(stub) == list(range(1, 11))
    assert not any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )
    assert HistorySummaryStore(tmp_path).load(QUEUE_KEY) is None


async def test_over_threshold_compacts_earliest_sixty_percent(tmp_path) -> None:
    """20 条消息（阈值 10）→ 最早的 12 条进总结，剩下 8 条照常渲染。"""
    provider = _Provider()
    store = HistorySummaryStore(tmp_path)
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(history_compaction_threshold_messages=10),
    )
    queue = _queue(20)

    messages = await _prepare(stub, queue)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.summary == SUMMARY
    assert record.covered_count == 12
    assert record.max_covered_message_id == 12
    assert record.updated_at > 0
    assert _rendered_ids(stub) == list(range(13, 21))

    # 送进压缩器的正是最早的 12 条
    transcript = provider.transcripts
    for message_id in range(1, 13):
        assert f"msg#{message_id:04d}" in transcript
    for message_id in range(13, 21):
        assert f"msg#{message_id:04d}" not in transcript

    # 总结作为 <compacted-summary> 注入在 system 之后、聊天记录之前
    assert messages[0] == {"role": "system", "content": "system prompt"}
    assert COMPACT_MARKER_OPEN in messages[1]["content"]
    assert COMPACT_MARKER_CLOSE in messages[1]["content"]
    assert SUMMARY in messages[1]["content"]
    assert messages[2]["content"].startswith("历史")


async def test_summary_respects_target_chars(tmp_path) -> None:
    """provider 超长输出：仍然保证注入的总结 ≤ target_chars。"""
    provider = _Provider(content="长" * 5000)
    store = HistorySummaryStore(tmp_path)
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(
            history_compaction_threshold_messages=10,
            history_compaction_target_chars=300,
        ),
    )

    await _prepare(stub, _queue(20))

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert len(record.summary) <= 300


async def test_rolling_update_merges_old_summary_and_skips_covered(tmp_path) -> None:
    """第二轮压缩必须带上旧总结，且不再重复压缩已被覆盖的消息。"""
    provider = _Provider()
    store = HistorySummaryStore(tmp_path)
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(history_compaction_threshold_messages=10),
    )
    queue = _queue(20)
    await _prepare(stub, queue)
    first = store.load(QUEUE_KEY)
    assert first is not None and first.max_covered_message_id == 12

    # 再收到 20 条：未覆盖候选 = 8（13..20）+ 20（21..40）= 28 → 压 16 条（13..28）
    for index in range(20):
        message_id = 21 + index
        queue.push(
            QUEUE_KEY,
            _group_message(message_id, f"msg#{message_id:04d}"),
            occurred_at=1_700_000_100,
        )

    provider.calls.clear()
    await _prepare(stub, queue)

    second = store.load(QUEUE_KEY)
    assert second is not None
    assert second.max_covered_message_id == 28
    assert second.covered_count == 28
    assert _rendered_ids(stub) == list(range(29, 41))

    transcript = provider.transcripts
    # 旧总结进了本轮请求（滚动合并）
    assert SUMMARY in transcript
    # 已覆盖的 1..12 不再被重复压缩
    for message_id in range(1, 13):
        assert f"msg#{message_id:04d}" not in transcript
    # 13..28 是本轮新压缩的
    for message_id in range(13, 29):
        assert f"msg#{message_id:04d}" in transcript


async def test_summary_is_reused_across_restart(tmp_path) -> None:
    """重启（新 store 实例 / 新编排器）后总结仍可用：只注入，不重新压缩。"""
    store = HistorySummaryStore(tmp_path)
    first_provider = _Provider()
    stub = _Stub(
        provider=first_provider,
        store=store,
        config=_config(history_compaction_threshold_messages=10),
    )
    queue = _queue(20)
    await _prepare(stub, queue)

    restarted_provider = _Provider()
    restarted = _Stub(
        provider=restarted_provider,
        store=HistorySummaryStore(tmp_path),
        config=_config(history_compaction_threshold_messages=500),
    )
    messages = await _prepare(restarted, queue)

    assert restarted_provider.calls == []  # 未达阈值，不重新压缩
    assert SUMMARY in messages[1]["content"]
    assert _rendered_ids(restarted) == list(range(13, 21))


# ── 队列淘汰 ────────────────────────────────────────────────────────


async def test_evicted_queue_entries_are_captured_and_compacted(tmp_path) -> None:
    """队列窗口装不下被挤掉的消息：捕获进待压缩缓冲，重建时参与压缩（不丢数据）。"""
    provider = _Provider()
    store = HistorySummaryStore(tmp_path)
    stub = _Stub(
        provider=provider,
        store=store,
        # 阈值远高于队列容量：靠「发生过淘汰」触发
        config=_config(history_compaction_threshold_messages=500),
    )
    queue = _queue(25, max_size=10)

    # 队列只留最新 10 条，另外 15 条进了待压缩缓冲
    assert [m.message_id for m in queue.iterate_from_oldest(QUEUE_KEY)] == list(
        range(16, 26)
    )
    pending_ids = [
        entry.message.message_id
        for entry in queue.pending_evicted_entries(QUEUE_KEY)
        if entry.message is not None
    ]
    assert pending_ids == list(range(1, 16))

    await _prepare(stub, queue)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.max_covered_message_id == 15
    # 被淘汰的 15 条进了总结，缓冲随之清空
    assert queue.pending_evicted_entries(QUEUE_KEY) == []
    transcript = provider.transcripts
    for message_id in range(1, 16):
        assert f"msg#{message_id:04d}" in transcript
    assert _rendered_ids(stub) == list(range(16, 26))


async def test_evicted_entries_survive_failed_compaction(tmp_path) -> None:
    """压缩失败：被淘汰的消息照样渲染（不丢），缓冲保留待下次再压。"""
    stub = _Stub(
        provider=_BrokenProvider(),
        store=HistorySummaryStore(tmp_path),
        config=_config(history_compaction_threshold_messages=500),
    )
    queue = _queue(25, max_size=10)

    messages = await _prepare(stub, queue)

    # 15 条淘汰消息 + 10 条窗口消息全部渲染
    assert _rendered_ids(stub) == list(range(1, 26))
    assert len(queue.pending_evicted_entries(QUEUE_KEY)) == 15
    assert HistorySummaryStore(tmp_path).load(QUEUE_KEY) is None
    assert not any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )


# ── 失败回退 ────────────────────────────────────────────────────────


async def test_provider_failure_keeps_old_summary_and_all_messages(tmp_path) -> None:
    store = HistorySummaryStore(tmp_path)
    provider = _Provider()
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(history_compaction_threshold_messages=10),
    )
    queue = _queue(20)
    await _prepare(stub, queue)
    before = store.load(QUEUE_KEY)
    assert before is not None

    # 第二轮压缩失败：旧总结保留，未覆盖的消息一条不丢（13..20 全部照常渲染）
    for index in range(20):
        message_id = 21 + index
        queue.push(
            QUEUE_KEY,
            _group_message(message_id, f"msg#{message_id:04d}"),
            occurred_at=1_700_000_100,
        )
    stub._provider = _BrokenProvider()
    messages = await _prepare(stub, queue)

    after = store.load(QUEUE_KEY)
    assert after is not None
    assert after.summary == before.summary
    assert after.covered_count == before.covered_count
    assert SUMMARY in messages[1]["content"]
    assert _rendered_ids(stub) == list(range(13, 41))


async def test_empty_response_keeps_messages_and_does_not_inject(tmp_path) -> None:
    stub = _Stub(
        provider=_Provider(content="   "),
        store=HistorySummaryStore(tmp_path),
        config=_config(history_compaction_threshold_messages=10),
    )
    messages = await _prepare(stub, _queue(20))

    assert HistorySummaryStore(tmp_path).load(QUEUE_KEY) is None
    assert _rendered_ids(stub) == list(range(1, 21))
    assert not any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )


async def test_internal_error_falls_back_without_losing_messages(tmp_path, monkeypatch) -> None:
    """压缩链路自身抛异常：整段跳过，但已淘汰的条目照常补渲染（不丢消息）。"""
    stub = _Stub(
        provider=_Provider(),
        store=HistorySummaryStore(tmp_path),
        config=_config(history_compaction_threshold_messages=10),
    )
    queue = _queue(25, max_size=10)

    async def boom(*args, **kwargs):
        raise RuntimeError("internal boom")

    monkeypatch.setattr(stub, "_summarize_history_entries", boom)

    messages = await _prepare(stub, queue)

    assert _rendered_ids(stub) == list(range(1, 26))
    assert HistorySummaryStore(tmp_path).load(QUEUE_KEY) is None
    assert not any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )


# ── 开关 ────────────────────────────────────────────────────────────


async def test_disabled_config_never_compacts(tmp_path) -> None:
    provider = _Provider()
    stub = _Stub(
        provider=provider,
        store=HistorySummaryStore(tmp_path),
        config=_config(
            history_compaction_enabled=False,
            history_compaction_threshold_messages=5,
        ),
    )
    messages = await _prepare(stub, _queue(20, max_size=10))

    assert provider.calls == []
    assert HistorySummaryStore(tmp_path).load(QUEUE_KEY) is None
    assert len(stub.render_queue.entries(QUEUE_KEY)) == 10  # 原始窗口
    assert not any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )


# ── 普通模式（common）生成入口 ──────────────────────────────────────


class _CommonStub(GenerateMixin, AgentPromptMixin):
    """common 模式的 _generate_reply 桩：只保留生成与历史压缩两条链路。"""

    def __init__(self, *, provider, store, config, queue) -> None:
        self._provider = provider
        self._adapter = None
        self._prompt_builder = None
        self._prompt_store = None
        self._config = config
        self._logger = NullLogger()
        self._history_summary_store_instance = store
        self._group_queue = queue
        self._friend_queue = None
        self.render_queue: MessageQueue | None = None

    def _is_official_platform(self, event) -> bool:
        return False

    def _is_at_mentioned_event(self, event) -> bool:
        return False

    def _native_vision_active(self) -> bool:
        return False

    def _event_bot_account(self, event) -> int:
        return 0

    def _resolve_last_reply(self, queue, queue_key):
        return None, False

    def _flow_queue_key(self, event) -> str:
        return str(event.conversation_ref.id)

    def _inject_runtime_blocks(self, messages, **kwargs) -> None:
        return None

    def _record_flow_request(self, *args, **kwargs) -> None:
        return None

    def _record_cache_request(self, *args, **kwargs) -> None:
        return None

    def _record_debug(self, name, *args, **kwargs) -> None:
        return None

    def _get_model_response_timeout_seconds(self, event) -> float:
        return 30.0

    async def _record_context(self, *args, **kwargs) -> None:
        return None

    async def _emit_runtime_event(self, name, event, **payload):
        return SimpleNamespace(consumed=False, payload=payload, result=None)

    async def _build_role_messages(
        self,
        event,
        queue,
        queue_key,
        *,
        numbering=None,
        last_reply_message_id=None,
        all_new=False,
    ):
        from neobot_app.prompt.role_messages import build_role_messages

        self.render_queue = queue
        return build_role_messages(
            queue,
            queue_key,
            numbering=numbering,
            bot_account=0,
            last_reply_message_id=last_reply_message_id,
            all_new=all_new,
        )


async def test_common_mode_generation_compacts_history(tmp_path) -> None:
    """common 模式每次回复都等于重建管线：同样触发历史总结并注入在历史之前。"""
    provider = _Provider(content=SUMMARY)  # 生成的回复沿用同一份内容
    store = HistorySummaryStore(tmp_path)
    queue = _queue(20)
    stub = _CommonStub(
        provider=provider,
        store=store,
        config=_config(history_compaction_threshold_messages=10),
        queue=queue,
    )
    event = _event()

    await stub._generate_reply(event, "system prompt", [{"role": "user", "content": "占位"}])

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.covered_count == 12

    sent = [call for call in provider.calls if call[0]["content"] == "system prompt"][-1]
    assert sent[0] == {"role": "system", "content": "system prompt"}
    assert COMPACT_MARKER_OPEN in sent[1]["content"]
    assert SUMMARY in sent[1]["content"]

    # 被覆盖的 1..12 不再渲染，13..20 照常渲染
    rendered = "\n".join(str(message.get("content", "")) for message in sent)
    for message_id in range(13, 21):
        assert f"msg#{message_id:04d}" in rendered
    for message_id in range(1, 13):
        assert f"msg#{message_id:04d}" not in rendered
