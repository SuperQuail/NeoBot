"""历史压缩测试共享替身与构造辅助。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment
from neobot_app.config.schemas.bot import BotConfig
from neobot_app.message.queue import MessageQueue, QueueEntryType, SelfSentToolCall
from neobot_app.prompt.role_messages import build_role_messages
from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.reply.orchestrator_parts.agent_pipeline import AgentPipelineMixin
from neobot_app.reply.orchestrator_parts.agent_prompt import AgentPromptMixin
from neobot_app.runtime.compact import COMPACT_MARKER_OPEN
from neobot_app.runtime.history_summary import HistorySummaryStore, build_record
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


# ── 按内容定位检查点（不依赖装配下标） ──────────────────────────────
#
# 检查点的位置本来就不是常量：装配顺序是 system → 聊天记录 → 检查点 → 尾部上下文，
# 历史行数由队列决定，尾部上下文也可能为空。所以这里一律按**内容**定位：标记
# （``<compacted-summary>``）找检查点，最新一条历史行的正文找历史区间的末尾。


def _content_index(messages: list[dict], needle: str) -> int:
    """第一条正文含 ``needle`` 的消息下标（找不到返回 -1）。"""
    for index, message in enumerate(messages):
        if needle in str(message.get("content", "")):
            return index
    return -1


def _checkpoint_index(messages: list[dict]) -> int:
    """唯一的 ``<compacted-summary>`` 检查点下标（缺失 / 重复都算失败）。"""
    indexes = [
        index
        for index, message in enumerate(messages)
        if COMPACT_MARKER_OPEN in str(message.get("content", ""))
    ]
    assert len(indexes) == 1, f"应当恰好有一条检查点，实际 {len(indexes)} 条"
    return indexes[0]


def _checkpoint(messages: list[dict]) -> dict:
    """按标记取那条检查点消息。"""
    return messages[_checkpoint_index(messages)]


def _checkpoint_after_history(messages: list[dict], newest_history: str) -> int:
    """断言检查点排在**所有历史行之后**，返回它的下标。

    ``newest_history`` 是最新一条历史行的正文：历史只追加，它就是历史区间的末尾，
    检查点必须严格排在它后面（落到 system 与历史之间会让整段历史跟着失效）。
    """
    history_index = _content_index(messages, newest_history)
    assert history_index > 0, f"历史区间的末尾（{newest_history!r}）不在消息里"
    index = _checkpoint_index(messages)
    assert index > history_index, "检查点没有排在聊天记录之后"
    return index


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


