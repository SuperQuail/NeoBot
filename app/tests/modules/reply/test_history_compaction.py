"""历史总结（history compaction）在「管线销毁触发 / 重建点渲染」上的行为。

规则（见 ``runtime/history_summary.py``）：

1. **触发点**：只有 agent 管线的**静默超时销毁**路径（``_suspend_group_chat`` /
   ``_suspend_private_chat`` 返回空、tail 函数返回 False 之前）触发一次压缩；
   重建点（``_history_compaction_view``）只读总结、只渲染，绝不启动压缩；
2. **压缩范围**：未覆盖消息（淘汰缓冲 + 队列窗口，按身份去重、排除时间戳条目）总数
   ``<= history_compaction_keep_messages``（默认 200）不触发；否则压最早的 ``总数 - 200``
   条，最新的 200 条原样保留；
3. **后台静默**：压缩在后台任务里跑，不阻塞销毁与回复；回复期间用旧总结，压缩完成后
   的下一次重建才用新总结；
4. **不落盘**：总结只存在进程内存里，重启（新建 store / 新建实例）即丢；
5. **滚动更新**：不重启时每次压缩都带上内存里的旧总结一起再压；
6. **失败不丢消息**：上游超时标 ``timeout``、一般失败标 ``failed``，旧总结与全部
   未覆盖消息（含淘汰缓冲）一律保留；
7. **工具调用与思考**：被压掉的老消息里，工具调用的参数/结果与那轮 assistant 的
   思考内容都进 transcript（随后进总结）；最近 200 条的重建结果**逐字节不变**。
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment
from neobot_app.config.schemas.bot import BotConfig
from neobot_app.message.queue import MessageQueue, QueueEntryType, SelfSentToolCall
from neobot_app.prompt.role_messages import build_role_messages
from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.reply.orchestrator_parts.agent_pipeline import AgentPipelineMixin
from neobot_app.reply.orchestrator_parts.agent_prompt import AgentPromptMixin
from neobot_app.reply.orchestrator_parts.agent_state import AgentLoopState
from neobot_app.reply.orchestrator_parts.generate import GenerateMixin
from neobot_app.runtime.compact import COMPACT_MARKER_CLOSE, COMPACT_MARKER_OPEN
from neobot_app.runtime.history_summary import (
    COMPACTION_STATE_FAILED,
    COMPACTION_STATE_OK,
    COMPACTION_STATE_TIMEOUT,
    HistorySummaryStore,
    build_record,
)
from neobot_contracts.ports.logging import NullLogger

QUEUE_KEY = "42"
SUMMARY = "## Participants\n- 小明 / 小刚\n## Open Threads\n- (none)"
OLD_SUMMARY = "## Participants\n- 旧总结里的老朋友们\n## Open Threads\n- (none)"
NEW_SUMMARY = "## Participants\n- 新总结里的老朋友们\n## Open Threads\n- (none)"
KEEP = 200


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


class _BlockingProvider(_Provider):
    """卡在 ``release`` 事件上的 provider：用来验证「压缩不阻塞」。"""

    def __init__(self, content: str = SUMMARY) -> None:
        super().__init__(content)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, messages):
        self.calls.append(messages)
        self.started.set()
        await self.release.wait()
        return {"role": "assistant", "content": self.content}


class _BrokenProvider:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error or RuntimeError("provider down")
        self.calls: list[list[dict]] = []

    async def chat(self, messages):
        self.calls.append(messages)
        raise self.error


class _Stub(AgentPromptMixin, AgentPipelineMixin):
    """只保留历史压缩 / 重建 / 销毁路径依赖的最小桩。"""

    def __init__(self, *, provider=None, store=None, config=None) -> None:
        self._config = config
        self._bot_profile = None
        self._markdown_skills = None
        self._skill_manager = None
        self._provider = provider
        self._prompt_store = None
        self._logger = NullLogger()
        self._closed = False
        self._callback_tasks: set = set()
        self._history_summary_store_instance = store
        self.render_queue: MessageQueue | None = None
        self.debug_events: list[str] = []
        self.scheduled: list[str] = []

    # ── 重建点依赖 ──
    def _is_official_platform(self, event) -> bool:
        return False

    def _is_at_mentioned_event(self, event) -> bool:
        return False

    def _resolve_last_reply(self, queue, queue_key):
        return None, False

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
        return [{"role": "user", "content": f"历史{len(queue.entries(queue_key))}条"}]

    async def _build_prompt(self, event, queue, queue_key, **kwargs):
        return "system prompt"

    def _record_flow_prompt(self, *args, **kwargs):
        pass

    def _record_debug(self, name, *args, **kwargs):
        self.debug_events.append(str(name))

    def _take_unsent_marker(self, event):
        return False

    # ── 销毁路径依赖 ──
    def _get_group_chat_suspend_wait_seconds(self) -> int:
        return 14400

    def _get_private_chat_suspend_wait_seconds(self) -> int:
        return 300

    def _get_private_chat_max_tokens(self) -> int:
        return 10**9

    def _estimate_tokens(self, messages) -> int:
        return 0

    def _schedule_history_compaction(self, event, queue, queue_key) -> bool:
        """包一层：既能用真实实现，又能数清销毁路径调用了几次。"""
        self.scheduled.append(str(queue_key))
        return super()._schedule_history_compaction(event, queue, queue_key)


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


#: 混合队列里的 Bot 账号（自身发言要能认成 assistant 才能重建工具历史）
BOT_QQ = 10001


def _bot_message(message_id: int, text: str) -> GroupMessage:
    return GroupMessage(
        message_id=message_id,
        user_id=BOT_QQ,
        group_id=int(QUEUE_KEY),
        sender=PostMessageMessagesender(user_id=BOT_QQ, nickname="Bot"),
        message=[MessageSegment(type="text", data={"text": text})],
        raw_message=text,
    )


def _mixed_queue(*, old: int = 120, recent: int = 200, max_size: int = 100) -> MessageQueue:
    """混合消息流：普通消息 + 非发送工具调用 + 自身发言，每条都带唯一标记。

    - 最早 ``old`` 条带 ``old-`` 标记（会被压进总结）：其中既有 ``TOOL_CALL`` 条目
      （参数 / 结果 / 思考），也有带工具元数据的自身发言（send_reply + 思考）；
    - 之后 ``recent`` 条带 ``new-`` 标记（最近 200 条，必须原样保留）。

    ``max_size`` 小于总权重，所以最早的条目会被挤进**淘汰缓冲** —— 压缩候选同时
    来自缓冲与窗口。
    """
    queue = MessageQueue(
        max_size=max_size,
        timestamp_interval_seconds=3600,
        bot_account=BOT_QQ,
    )
    counter = 0
    for batch, tag in ((old, "old"), (recent, "new")):
        for _ in range(batch):
            counter += 1
            slot = counter % 3
            at = 1_700_000_000 + counter
            if slot == 0:
                queue.push_tool_call(
                    QUEUE_KEY,
                    SelfSentToolCall(
                        name="web_search",
                        arguments={"query": f"{tag}-arg-{counter}"},
                        result={"ok": True, "value": f"{tag}-result-{counter}"},
                        ok=True,
                        compact=True,
                        call_id=f"call-{tag}-{counter}",
                        reasoning=f"{tag}-think-{counter}",
                    ),
                    occurred_at=at,
                )
            elif slot == 1:
                queue.push(
                    QUEUE_KEY,
                    _bot_message(-counter, f"{tag}-say-{counter}"),
                    tool_call=SelfSentToolCall(
                        name="send_reply",
                        arguments={"text": f"{tag}-say-{counter}"},
                        result={"ok": True, "message_id": str(counter)},
                        ok=True,
                        call_id=f"say-{tag}-{counter}",
                        reasoning=f"{tag}-say-think-{counter}",
                    ),
                    occurred_at=at,
                )
            else:
                queue.push(
                    QUEUE_KEY,
                    _group_message(counter, f"{tag}-msg-{counter}"),
                    occurred_at=at,
                )
    return queue


def _ordered_entries(queue: MessageQueue) -> list:
    """该会话全量条目（淘汰缓冲 + 队列窗口，最旧在前），不含时间戳条目。"""
    ordered = [*queue.pending_evicted_entries(QUEUE_KEY), *queue.entries(QUEUE_KEY)]
    return [entry for entry in ordered if entry.kind != QueueEntryType.TIMESTAMP]


def _rebuilt(view: MessageQueue) -> list[dict]:
    """渲染视图的角色消息重建（与生产同一条 ``build_role_messages``）。"""
    return build_role_messages(view, QUEUE_KEY, bot_account=BOT_QQ)


def _push(queue: MessageQueue, first_id: int, count: int) -> None:
    for index in range(count):
        message_id = first_id + index
        queue.push(
            QUEUE_KEY,
            _group_message(message_id, f"msg#{message_id:04d}"),
            occurred_at=1_700_000_100,
        )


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


def _has_summary_marker(messages: list[dict]) -> bool:
    return any(
        COMPACT_MARKER_OPEN in str(message.get("content", "")) for message in messages
    )


async def _drain(stub: _Stub, queue_key: str = QUEUE_KEY) -> None:
    """等后台压缩任务跑完（没有任务时立刻返回）。"""
    task = stub._history_compaction_tasks().get(queue_key)
    if task is not None:
        await task


async def _prepare(stub: _Stub, queue: MessageQueue) -> list[dict]:
    _, _, messages, _, _, _ = await stub._prepare_agent_messages(
        _event(), queue, QUEUE_KEY
    )
    return messages


def _seed_summary(store: HistorySummaryStore, queue: MessageQueue, ids: range, text: str):
    """把一批消息标成「已被总结覆盖」，模拟上一轮压缩的产出。

    覆盖集合按「淘汰缓冲 + 队列窗口」取身份 —— 被覆盖的消息多半已经被挤出窗口、
    正躺在待压缩缓冲里。
    """
    covered = [
        queue.entry_identity(entry)
        for entry in [*queue.pending_evicted_entries(QUEUE_KEY), *queue.entries(QUEUE_KEY)]
        if entry.message is not None and entry.message.message_id in ids
    ]
    store.save(
        build_record(
            queue_key=QUEUE_KEY,
            summary=text,
            covered_keys=covered,
            max_covered_message_id=max(ids),
            covered_count=len(covered),
        )
    )


# ── 触发：只发生在销毁路径 ──────────────────────────────────────────


async def test_destroy_below_keep_does_not_compact() -> None:
    """消息总数正好 200（= 保留条数）：销毁时不触发任何压缩。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())

    started = stub._schedule_history_compaction(_event(), _queue(KEEP), QUEUE_KEY)

    assert started is False
    assert provider.calls == []
    assert store.load(QUEUE_KEY) is None


async def test_destroy_over_keep_compacts_the_oldest_excess() -> None:
    """260 条未覆盖消息 → 压最早的 60 条（260 - 200），最新 200 条原样留着。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)  # 窗口 200（61..260）+ 待压缩缓冲 60（1..60）

    started = stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    assert started is True
    await _drain(stub)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.summary == SUMMARY
    assert record.covered_count == 60
    assert record.max_covered_message_id == 60
    assert record.updated_at > 0
    assert stub.history_compaction_state(QUEUE_KEY).state == COMPACTION_STATE_OK

    # 送进压缩器的正是最早的 60 条，最新的 200 条一条都没进去
    transcript = provider.transcripts
    for message_id in range(1, 61):
        assert f"msg#{message_id:04d}" in transcript
    for message_id in range(61, 261):
        assert f"msg#{message_id:04d}" not in transcript

    # 覆盖集合覆盖的也是那 60 条
    assert record.covered_count == 60
    assert queue.pending_evicted_entries(QUEUE_KEY) == []
    assert [entry.message.message_id for entry in queue.entries(QUEUE_KEY) if entry.message] == list(
        range(61, 261)
    )


async def test_group_pipeline_tail_schedules_compaction_on_silent_timeout() -> None:
    """群聊挂起静默超时（返回空）→ 销毁前触发一次压缩，并照常返回 False 结束管线。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    async def _suspend(source, snapshot, queue_key):
        return [], None, None

    stub._suspend_group_chat = _suspend

    keep_running = await stub._agent_group_pipeline_tail(
        event=_event(),
        queue=queue,
        queue_copy=queue.clone(QUEUE_KEY),
        queue_key=QUEUE_KEY,
        messages=[],
        numbering=None,
        rendered_user_ids=set(),
        state=AgentLoopState(is_group=True),
        is_group=True,
        reset_silent_deadline=lambda: None,
    )
    await _drain(stub)

    assert keep_running is False  # 管线照常销毁，不等压缩
    assert stub.scheduled == [QUEUE_KEY]
    assert store.load(QUEUE_KEY) is not None
    assert len(provider.calls) == 1


async def test_private_pipeline_tail_schedules_compaction_on_silent_timeout() -> None:
    """私聊挂起静默超时同样触发一次压缩（与群聊销毁路径一致）。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    async def _suspend(source, snapshot, queue_key):
        return [], None

    stub._suspend_private_chat = _suspend

    keep_running = await stub._agent_private_pipeline_tail(
        event=_event(),
        queue_key=QUEUE_KEY,
        queue=queue,
        queue_copy=queue.clone(QUEUE_KEY),
        numbering=None,
        messages=[],
        state=AgentLoopState(),
        native_vision_active=False,
        vision_context=SimpleNamespace(request_messages=lambda messages: messages),
    )
    await _drain(stub)

    assert keep_running is False
    assert stub.scheduled == [QUEUE_KEY]
    assert store.load(QUEUE_KEY) is not None


async def test_no_compaction_when_pipeline_keeps_running() -> None:
    """挂起期间有新消息 → 管线继续活着，不该触发压缩。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    async def _suspend(source, snapshot, queue_key):
        return [], "后台通知", None

    stub._suspend_group_chat = _suspend

    keep_running = await stub._agent_group_pipeline_tail(
        event=_event(),
        queue=queue,
        queue_copy=queue.clone(QUEUE_KEY),
        queue_key=QUEUE_KEY,
        messages=[],
        numbering=None,
        rendered_user_ids=set(),
        state=AgentLoopState(is_group=True),
        is_group=True,
        reset_silent_deadline=lambda: None,
    )

    assert keep_running is True
    assert stub.scheduled == []
    assert provider.calls == []
    assert store.load(QUEUE_KEY) is None


# ── 后台静默：不阻塞、单飞、旧总结先用 ──────────────────────────────


async def test_compaction_runs_in_background_without_blocking_destroy() -> None:
    """provider 卡住时：销毁立刻返回，重建点照常工作，压缩仍在后台跑。"""
    provider = _BlockingProvider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    started = stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    assert started is True
    # 还没等 provider：任务已在跑，销毁/回复都不被阻塞
    assert stub.history_compaction_running(QUEUE_KEY) is True

    await provider.started.wait()
    # 压缩还在后台卡着时，重建点照常渲染（这一轮没有总结可用）
    messages = await _prepare(stub, queue)
    assert _has_summary_marker(messages) is False
    assert stub.history_compaction_running(QUEUE_KEY) is True

    provider.release.set()
    await _drain(stub)
    assert stub.history_compaction_running(QUEUE_KEY) is False
    assert store.load(QUEUE_KEY) is not None


async def test_single_flight_per_queue_key() -> None:
    """同一会话已有压缩在跑：再次销毁不重复启动。"""
    provider = _BlockingProvider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    assert stub._schedule_history_compaction(_event(), queue, QUEUE_KEY) is True
    await provider.started.wait()
    assert stub._schedule_history_compaction(_event(), queue, QUEUE_KEY) is False
    assert len(provider.calls) == 1

    provider.release.set()
    await _drain(stub)


async def test_rebuild_uses_old_summary_then_new_summary_after_completion() -> None:
    """回复期间用旧总结；后台压完后，下一次重建才换成新总结。"""
    store = HistorySummaryStore()
    first_provider = _Provider(content=OLD_SUMMARY)
    stub = _Stub(provider=first_provider, store=store, config=_config())
    queue = _queue(260)

    # 第一次销毁 → 压掉 1..60，产出旧总结
    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)
    first = store.load(QUEUE_KEY)
    assert first is not None and first.summary == OLD_SUMMARY

    # 又来了 60 条：51..110 被挤出窗口进待压缩缓冲，未覆盖 = 110? 不 ——
    # 未覆盖 = 51..110（60 条缓冲）+ 111..320（200 条窗口）= 260 → 压最早的 60 条
    _push(queue, 261, 60)

    blocking = _BlockingProvider(content=NEW_SUMMARY)
    stub._provider = blocking
    assert stub._schedule_history_compaction(_event(), queue, QUEUE_KEY) is True
    await blocking.started.wait()

    # 压缩还在跑：这一轮重建用**旧总结**，被旧总结覆盖的 1..60 不渲染
    messages = await _prepare(stub, queue)
    assert OLD_SUMMARY in messages[1]["content"]
    assert NEW_SUMMARY not in messages[1]["content"]
    assert _rendered_ids(stub) == list(range(61, 321))

    blocking.release.set()
    await _drain(stub)
    second = store.load(QUEUE_KEY)
    assert second is not None
    assert second.summary == NEW_SUMMARY
    assert second.covered_count == 120

    # 下一次重建：新总结 + 只剩最新 200 条未覆盖消息
    messages = await _prepare(stub, queue)
    assert NEW_SUMMARY in messages[1]["content"]
    assert OLD_SUMMARY not in messages[1]["content"]
    assert _rendered_ids(stub) == list(range(121, 321))


async def test_rolling_compaction_feeds_previous_summary_into_next_request() -> None:
    """不重启时，第二次压缩的请求里带着第一次的总结（滚动更新）。"""
    store = HistorySummaryStore()
    provider = _Provider(content=OLD_SUMMARY)
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    _push(queue, 261, 60)
    provider.calls.clear()
    provider.content = NEW_SUMMARY
    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    transcript = provider.transcripts
    assert OLD_SUMMARY in transcript  # 旧总结进了本次请求
    for message_id in range(1, 61):
        assert f"msg#{message_id:04d}" not in transcript  # 已覆盖的不再重复压
    for message_id in range(61, 121):
        assert f"msg#{message_id:04d}" in transcript


# ── 内存存储：不落盘，重启即丢 ──────────────────────────────────────


async def test_summary_is_lost_on_restart_and_nothing_is_written_to_disk(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("NEOBOT_DATA_DIR", str(tmp_path / "data"))
    store = HistorySummaryStore()
    provider = _Provider()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)
    assert store.load(QUEUE_KEY) is not None

    # 不落盘：数据目录里什么文件都没有
    assert list(tmp_path.rglob("*")) == []

    # 重启（新的 store / 新的编排器实例）：总结没了，剩下的消息重新算未覆盖
    restarted = _Stub(provider=_Provider(), store=HistorySummaryStore(), config=_config())
    messages = await _prepare(restarted, queue)
    assert _has_summary_marker(messages) is False
    # 被压进总结的 60 条随成功压缩一起清出了淘汰缓冲，窗口里剩下的 200 条照常渲染
    assert _rendered_ids(restarted) == list(range(61, 261))


# ── 重建点：只读总结、只渲染 ────────────────────────────────────────


async def test_agent_rebuild_injects_summary_and_hides_covered_messages() -> None:
    provider = _Provider()
    store = HistorySummaryStore()
    queue = _queue(260)
    _seed_summary(store, queue, range(1, 61), OLD_SUMMARY)
    stub = _Stub(provider=provider, store=store, config=_config())

    messages = await _prepare(stub, queue)

    # 重建点只读：不启动任何压缩
    assert provider.calls == []
    assert messages[0] == {"role": "system", "content": "system prompt"}
    assert COMPACT_MARKER_OPEN in messages[1]["content"]
    assert COMPACT_MARKER_CLOSE in messages[1]["content"]
    assert OLD_SUMMARY in messages[1]["content"]
    assert messages[2]["content"].startswith("历史")
    # 被覆盖的 1..60 不渲染，最新 200 条 + 未覆盖缓冲照常渲染
    assert _rendered_ids(stub) == list(range(61, 261))


async def test_common_mode_generation_injects_summary_without_compacting() -> None:
    """common 模式同样只注入总结、不触发压缩。"""
    provider = _Provider(content="好的")
    store = HistorySummaryStore()
    queue = _queue(260)
    _seed_summary(store, queue, range(1, 61), OLD_SUMMARY)
    stub = _CommonStub(provider=provider, store=store, config=_config(), queue=queue)

    await stub._generate_reply(
        _event(), "system prompt", [{"role": "user", "content": "占位"}]
    )

    # 只发了这一条回复请求，没有任何压缩请求
    assert len(provider.calls) == 1
    sent = provider.calls[0]
    assert sent[0] == {"role": "system", "content": "system prompt"}
    assert OLD_SUMMARY in sent[1]["content"]
    rendered = "\n".join(str(message.get("content", "")) for message in sent)
    for message_id in range(61, 261):
        assert f"msg#{message_id:04d}" in rendered
    for message_id in range(1, 61):
        assert f"msg#{message_id:04d}" not in rendered


# ── 淘汰缓冲 ────────────────────────────────────────────────────────


async def test_evicted_buffer_entries_are_compacted_and_dropped() -> None:
    """窗口装不下被挤掉的消息进待压缩缓冲，销毁时参与压缩并随之清出。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(260, max_size=50)  # 窗口 211..260，缓冲 1..210

    assert len(queue.pending_evicted_entries(QUEUE_KEY)) == 210

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.covered_count == 60  # 260 - 200
    assert record.max_covered_message_id == 60
    # 压进总结的 60 条从缓冲里清掉，剩下 150 条未覆盖缓冲（61..210）+ 窗口
    pending_ids = [
        entry.message.message_id
        for entry in queue.pending_evicted_entries(QUEUE_KEY)
        if entry.message is not None
    ]
    assert pending_ids == list(range(61, 211))
    transcript = provider.transcripts
    for message_id in range(1, 61):
        assert f"msg#{message_id:04d}" in transcript

    # 重建视图 = 未覆盖缓冲 + 窗口 = 最新 200 条
    await _prepare(stub, queue)
    assert _rendered_ids(stub) == list(range(61, 261))


async def test_failed_compaction_keeps_evicted_buffer_and_old_summary() -> None:
    """一般失败：旧总结保留，淘汰缓冲原封不动，消息一条不丢。"""
    store = HistorySummaryStore()
    queue = _queue(300, max_size=50)  # 窗口 251..300，缓冲 1..250
    _seed_summary(store, queue, range(1, 61), OLD_SUMMARY)
    store_answer = store.load(QUEUE_KEY)
    assert store_answer is not None

    stub = _Stub(provider=_BrokenProvider(), store=store, config=_config())
    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    state = stub.history_compaction_state(QUEUE_KEY)
    assert state.state == COMPACTION_STATE_FAILED
    after = store.load(QUEUE_KEY)
    assert after is not None
    assert after.summary == OLD_SUMMARY
    assert after.covered_count == store_answer.covered_count

    # 未覆盖的 61..250 仍在缓冲里，一条不少（被压的 61..100 因为失败没被清掉）
    pending_ids = [
        entry.message.message_id
        for entry in queue.pending_evicted_entries(QUEUE_KEY)
        if entry.message is not None
    ]
    assert pending_ids == list(range(61, 251))

    messages = await _prepare(stub, queue)
    assert OLD_SUMMARY in messages[1]["content"]
    assert _rendered_ids(stub) == list(range(61, 301))


async def test_upstream_timeout_marks_timeout_and_keeps_everything() -> None:
    """只有 provider 自己超时才标 timeout：不额外造超时，旧总结与消息全保留。"""
    store = HistorySummaryStore()
    queue = _queue(300, max_size=50)
    _seed_summary(store, queue, range(1, 61), OLD_SUMMARY)
    stub = _Stub(
        provider=_BrokenProvider(TimeoutError("upstream timed out")),
        store=store,
        config=_config(),
    )

    started = stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    assert started is True
    await _drain(stub)

    state = stub.history_compaction_state(QUEUE_KEY)
    assert state.state == COMPACTION_STATE_TIMEOUT
    assert state.finished_at >= state.started_at
    after = store.load(QUEUE_KEY)
    assert after is not None and after.summary == OLD_SUMMARY
    assert len(queue.pending_evicted_entries(QUEUE_KEY)) == 190

    messages = await _prepare(stub, queue)
    assert OLD_SUMMARY in messages[1]["content"]
    assert _rendered_ids(stub) == list(range(61, 301))


async def test_summary_respects_target_chars() -> None:
    """provider 超长输出：注入的总结仍然 ≤ history_compaction_target_chars。"""
    store = HistorySummaryStore()
    stub = _Stub(
        provider=_Provider(content="长" * 5000),
        store=store,
        config=_config(history_compaction_target_chars=300),
    )

    stub._schedule_history_compaction(_event(), _queue(260), QUEUE_KEY)
    await _drain(stub)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert len(record.summary) <= 300


async def test_disabled_config_never_compacts_and_never_injects() -> None:
    provider = _Provider()
    store = HistorySummaryStore()
    queue = _queue(260, max_size=50)
    _seed_summary(store, queue, range(1, 61), OLD_SUMMARY)
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(history_compaction_enabled=False),
    )

    assert stub._schedule_history_compaction(_event(), queue, QUEUE_KEY) is False
    assert provider.calls == []

    messages = await _prepare(stub, queue)
    assert _has_summary_marker(messages) is False
    # 既不注入总结也不补渲染淘汰条目：沿用原始窗口
    assert len(stub.render_queue.entries(QUEUE_KEY)) == 50


async def test_keep_messages_is_configurable() -> None:
    """保留条数可配：keep=50 时 260 条压掉 210 条，只留最新 50 条。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(
        provider=provider,
        store=store,
        config=_config(history_compaction_keep_messages=50),
    )
    queue = _queue(260)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.covered_count == 210
    await _prepare(stub, queue)
    assert _rendered_ids(stub) == list(range(211, 261))


# ── 工具调用（arguments/results）与思考内容进总结、最近 200 条原样保留 ──


async def test_compaction_transcript_carries_old_tool_calls_and_reasoning() -> None:
    """>200 条混合消息：总结输入含老工具调用的参数/结果与思考，最近 200 条一条不进。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _mixed_queue(old=120, recent=200)

    started = stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    assert started is True
    await _drain(stub)

    record = store.load(QUEUE_KEY)
    assert record is not None
    assert record.covered_count == 120  # 320 - 200

    transcript = provider.transcripts
    # 非发送工具调用的完整信息（工具名 + 参数 + 结果 + 思考）都在总结输入里
    assert "[工具调用] web_search 成功" in transcript
    for counter in (3, 6, 9, 120):
        assert f"old-arg-{counter}" in transcript
        assert f"old-result-{counter}" in transcript
        assert f"old-think-{counter}" in transcript
    # 自身发言（send_reply）的正文、参数与思考同样进总结
    for counter in (1, 4, 7, 118):
        assert f"old-say-{counter}" in transcript
        assert f"old-say-think-{counter}" in transcript
    assert "[工具调用] send_reply 成功" in transcript
    # 普通老消息照常可见
    assert "old-msg-2" in transcript

    # 最近 200 条（第 121..320 条）的任何内容都不在压缩输入里
    for counter in range(121, 321):
        tag = f"{counter}"
        assert f"new-arg-{tag}" not in transcript
        assert f"new-result-{tag}" not in transcript
        assert f"new-think-{tag}" not in transcript
        assert f"new-say-{tag}" not in transcript
        assert f"new-say-think-{tag}" not in transcript
        assert f"new-msg-{tag}" not in transcript


async def test_recent_200_messages_rebuild_byte_identical_after_compaction() -> None:
    """压缩只作用于最早那批：最近 200 条的重建结果（含工具调用/思考）逐字节不变。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _mixed_queue(old=120, recent=200)

    # 压缩前先把「最新 200 条」的角色消息重建出来当基准
    ordered = _ordered_entries(queue)
    recent_entries = ordered[-KEEP:]
    recent_identities = [queue.entry_identity(entry) for entry in recent_entries]
    recent_before = _rebuilt(queue.view_with_entries(QUEUE_KEY, recent_entries))
    # 思考已经在重建结果里（内部载体 extensions，不在协议顶层字段）
    assert any(
        (message.get("extensions") or {}).get("reasoning", {}).get("text", "").startswith("new-")
        for message in recent_before
    )
    assert not any("reasoning_content" in message for message in recent_before)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    # 渲染视图里剩下的正是最近 200 条，顺序与身份完全一致
    await _prepare(stub, queue)
    assert stub.render_queue is not None
    rendered = [
        entry
        for entry in stub.render_queue.entries(QUEUE_KEY)
        if entry.kind != QueueEntryType.TIMESTAMP
    ]
    assert [stub.render_queue.entry_identity(entry) for entry in rendered] == recent_identities

    # 逐字节一致：工具调用的参数/结果与思考一个字都没改
    assert _rebuilt(stub.render_queue) == recent_before


async def test_compaction_transcript_clips_oversized_tool_payloads() -> None:
    """老消息里的超长参数/结果/思考在总结输入里被限长（换回压缩可用的大小）。"""
    provider = _Provider()
    store = HistorySummaryStore()
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _queue(KEEP + 1, max_size=KEEP + 1)
    # 最早那一条换成超长工具调用（只有它会被压）
    queue.clear(QUEUE_KEY)
    queue.push_tool_call(
        QUEUE_KEY,
        SelfSentToolCall(
            name="read_file",
            arguments={"path": "p" * 20_000},
            result={"ok": True, "value": "r" * 20_000},
            ok=True,
            compact=True,
            call_id="call_big",
            reasoning="思" * 20_000,
        ),
        occurred_at=1_700_000_000,
    )
    _push(queue, 1, KEEP)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)

    transcript = provider.transcripts
    assert "[工具调用] read_file 成功" in transcript
    assert "…" in transcript  # 被截断而不是原样塞进去
    assert len(transcript) < 10_000


async def test_rolling_compaction_carries_previous_summary_and_new_old_tool_detail() -> None:
    """第二次压缩：请求里既有旧总结，也有这一批老工具调用的参数/结果/思考。"""
    store = HistorySummaryStore()
    provider = _Provider(content=OLD_SUMMARY)
    stub = _Stub(provider=provider, store=store, config=_config())
    queue = _mixed_queue(old=120, recent=200, max_size=100)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)
    assert store.load(QUEUE_KEY) is not None

    # 再来 30 条：上一批最近 200 里最旧的 30 条被挤出窗口、变成新的「老消息」
    for offset in range(30):
        counter = 320 + offset + 1
        queue.push(
            QUEUE_KEY,
            _group_message(counter, f"fresh-msg-{counter}"),
            occurred_at=1_700_000_500 + offset,
        )

    provider.calls.clear()
    provider.content = NEW_SUMMARY
    assert stub._schedule_history_compaction(_event(), queue, QUEUE_KEY) is True
    await _drain(stub)

    transcript = provider.transcripts
    assert OLD_SUMMARY in transcript  # 滚动：旧总结进本次请求
    # 新一批被压掉的老消息里含工具调用与思考（第 121..150 条）
    for counter in (123, 126):
        assert f"new-arg-{counter}" in transcript
        assert f"new-result-{counter}" in transcript
        assert f"new-think-{counter}" in transcript
    # 已经压过的更老内容不重复压
    for counter in (3, 6):
        assert f"old-arg-{counter}" not in transcript
    # 最新 200 条仍然一条都不进
    for counter in range(151, 321):
        assert f"new-arg-{counter}" not in transcript
    # 新来的 30 条消息本身就是最近 200 条的一部分
    assert "fresh-msg-321" not in transcript

    second = store.load(QUEUE_KEY)
    assert second is not None and second.summary == NEW_SUMMARY
    # 身份没因思考变化而漂移：覆盖数 = 第一批 120 + 这批 30
    assert second.covered_count == 150


async def test_reasoning_never_enters_top_level_message_fields() -> None:
    """思考走 extensions 内部载体：协议顶层字段一个都不许出现（否则 provider 400）。"""
    store = HistorySummaryStore()
    stub = _Stub(provider=_Provider(), store=store, config=_config())
    queue = _mixed_queue(old=120, recent=200)

    stub._schedule_history_compaction(_event(), queue, QUEUE_KEY)
    await _drain(stub)
    await _prepare(stub, queue)

    assert stub.render_queue is not None
    messages = _rebuilt(stub.render_queue)
    assert any(
        (message.get("extensions") or {}).get("reasoning", {}).get("text", "").startswith("new-")
        for message in messages
    )
    forbidden = {"reasoning", "reasoning_content", "thinking", "redacted_reasoning_content"}
    for message in messages:
        assert not (forbidden & set(message)), message


# ── 无本地超时（结构性保证） ────────────────────────────────────────


def test_history_compaction_path_has_no_local_deadline() -> None:
    """压缩链路里没有 asyncio.wait_for：只认 provider 自己的超时。"""
    from neobot_app.reply.orchestrator_parts import agent_prompt

    tree = ast.parse(Path(agent_prompt.__file__).read_text(encoding="utf-8"))
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "wait_for" not in called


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
        self._closed = False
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
