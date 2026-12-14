"""队列为历史压缩提供的三件能力：淘汰捕获、条目身份、裁剪渲染视图。"""

from __future__ import annotations

from neobot_adapter.model.basic import PostMessageMessagesender
from neobot_adapter.model.message import GroupMessage, MessageSegment
from neobot_app.message.queue import MessageQueue

KEY = "42"


def _message(message_id: int) -> GroupMessage:
    return GroupMessage(
        message_id=message_id,
        user_id=7,
        group_id=int(KEY),
        sender=PostMessageMessagesender(user_id=7, nickname="tester"),
        message=[MessageSegment(type="text", data={"text": f"msg#{message_id}"})],
        raw_message="",
    )


def _queue(max_size: int = 4) -> MessageQueue:
    # timestamp_interval_seconds 很大 + 固定 occurred_at：不插中间时间戳
    return MessageQueue(max_size=max_size, timestamp_interval_seconds=3600)


def _fill(queue: MessageQueue, count: int, *, start: int = 1) -> None:
    for index in range(count):
        queue.push(KEY, _message(start + index), occurred_at=1_700_000_000)


def test_evicted_entries_are_captured_not_dropped() -> None:
    queue = _queue(max_size=4)
    _fill(queue, 7)

    # 窗口只留最新 4 条
    assert [m.message_id for m in queue.iterate_from_oldest(KEY)] == [4, 5, 6, 7]
    # 被挤掉的 3 条进了待压缩缓冲（最旧在前）
    pending = queue.pending_evicted_entries(KEY)
    assert [entry.message.message_id for entry in pending] == [1, 2, 3]
    stats = queue.get_stats(KEY)
    assert stats is not None and stats.dropped_messages == 3


def test_timestamp_entries_are_not_buffered() -> None:
    queue = _queue(max_size=2)
    _fill(queue, 3)

    identities = [queue.entry_identity(e) for e in queue.pending_evicted_entries(KEY)]
    assert identities and all(not item.startswith("timestamp:") for item in identities)


def test_pushed_message_count_is_cumulative() -> None:
    queue = _queue(max_size=4)
    _fill(queue, 9)

    assert queue.pushed_message_count(KEY) == 9
    assert queue.size(KEY) == 4  # 窗口只有 4 条，累计量不受淘汰影响


def test_entry_identity_is_stable_and_unique() -> None:
    queue = _queue(max_size=4)
    _fill(queue, 3)

    entries = queue.entries(KEY)
    identities = [queue.entry_identity(entry) for entry in entries]
    assert len(set(identities)) == len(entries)
    assert any(item == "message:1" for item in identities)
    # 同一条消息重复取身份不变
    assert queue.entry_identity(entries[-1]) == queue.entry_identity(entries[-1])


def test_drop_evicted_entries_removes_only_targets() -> None:
    queue = _queue(max_size=3)
    _fill(queue, 6)
    assert len(queue.pending_evicted_entries(KEY)) == 3

    removed = queue.drop_evicted_entries(KEY, {"message:1", "message:2"})

    assert removed == 2
    assert [e.message.message_id for e in queue.pending_evicted_entries(KEY)] == [3]


def test_clear_resets_eviction_buffer_and_counter() -> None:
    queue = _queue(max_size=3)
    _fill(queue, 6)

    queue.clear(KEY)

    assert queue.pending_evicted_entries(KEY) == []
    assert queue.pushed_message_count(KEY) == 0


def test_view_with_entries_renders_only_given_entries() -> None:
    queue = _queue(max_size=4)
    _fill(queue, 6)
    entries = queue.entries(KEY)
    kept = [entry for entry in entries if getattr(entry.message, "message_id", None) in (5, 6)]

    view = queue.view_with_entries(KEY, kept)

    assert [e.message.message_id for e in view.entries(KEY)] == [5, 6]
    assert view.size(KEY) == 2
    # 源队列不受影响
    assert [m.message_id for m in queue.iterate_from_oldest(KEY)] == [3, 4, 5, 6]
    # 视图仍是可渲染的队列（文本渲染走同一套实现）
    assert "msg#5" in view.to_text(KEY)
    assert "msg#3" not in view.to_text(KEY)


def test_view_with_entries_supports_unknown_key() -> None:
    queue = _queue(max_size=4)
    view = queue.view_with_entries("other", [])

    assert view.entries("other") == []
    assert view.size("other") == 0
