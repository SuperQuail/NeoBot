"""历史压缩支撑：淘汰条目捕获、条目身份与「只含未覆盖条目」的渲染视图。

聊天管线重建时要把「较早的历史」滚成一份总结（见 ``runtime/history_summary.py``），
队列为此提供三件能力：

1. **淘汰捕获**：容量满时被 ``popleft`` 的条目不再悄悄丢弃，而是进该 key 的待压缩缓冲，
   下次重建管线时与队列窗口一起参与压缩 —— 这是「不丢数据」的落点；
2. **条目身份**：给条目一个稳定的字符串身份（``message:<id>`` / ``poke:...`` 等），
   总结记录「覆盖了哪些条目」就靠它，从而避免同一批消息被重复压缩/重复渲染；
3. **渲染视图**：``view_with_entries`` 返回一个只含给定条目的克隆，用来渲染
   「未被总结覆盖的那部分历史 + 已淘汰但还没被总结覆盖的条目」。
"""

from __future__ import annotations

import copy
from collections import deque
from typing import Deque
from typing import Iterable
from typing import List
from typing import Optional

from .common import QueueEntry, QueueEntryType

#: 单会话待压缩缓冲的条目上限系数（上限 = max(1000, max_size * 系数)）。
#:
#: 正常路径下重建管线时压缩就会消费掉它，这个上限只是异常情况（长时间没有管线重建、
#: 或配置关掉了历史压缩）下的兜底，避免常驻内存无限增长。
EVICTED_BUFFER_LIMIT_FACTOR = 5


class _QueueHistoryMixin:
    def _evicted_bucket(self, key: str) -> Deque[QueueEntry]:
        bucket = self._evicted_entries.get(key)
        if bucket is None:
            limit = max(1000, int(self.max_size) * EVICTED_BUFFER_LIMIT_FACTOR)
            bucket = deque(maxlen=limit)
            self._evicted_entries[key] = bucket
        return bucket

    # ── 淘汰捕获 ──

    def _capture_evicted_entry(self, key: str, entry: QueueEntry) -> None:
        """把被容量淘汰的条目放进该会话的待压缩缓冲（时间戳条目不需要）。"""
        if entry.kind == QueueEntryType.TIMESTAMP:
            return
        self._evicted_bucket(key).append(entry)

    def pending_evicted_entries(self, key: str) -> List[QueueEntry]:
        """该会话被队列淘汰、还没被总结覆盖的条目（最旧在前）。"""
        return list(self._evicted_entries.get(key, ()))

    def drop_evicted_entries(self, key: str, identities: Iterable[str]) -> int:
        """从待压缩缓冲里移除给定身份的条目，返回移除条数。

        被压缩进总结的条目、以及早已被旧总结覆盖的条目都要从这里清掉，
        否则缓冲会永久残留，并反复触发压缩。
        """
        bucket = self._evicted_entries.get(key)
        if not bucket:
            return 0
        targets = {str(identity) for identity in identities}
        if not targets:
            return 0
        kept: List[QueueEntry] = []
        removed = 0
        for entry in bucket:
            if self.entry_identity(entry) in targets:
                removed += 1
                continue
            kept.append(entry)
        if removed:
            self._evicted_entries[key] = deque(
                kept, maxlen=getattr(bucket, "maxlen", None)
            )
        return removed

    def clear_evicted_entries(self, key: Optional[str] = None) -> None:
        if key is None:
            self._evicted_entries.clear()
        else:
            self._evicted_entries.pop(key, None)

    # ── 身份与累计量 ──

    def entry_identity(self, entry: QueueEntry) -> str:
        """条目的稳定身份（同一 message_id 跨轮、跨重启都是同一个串）。"""
        return self._entry_fingerprint(entry)

    def pushed_message_count(self, key: str) -> int:
        """该会话累计入队的消息条数（队列进程内累计，含已被淘汰的部分）。"""
        return int(self._pushed_message_counts.get(key, 0) or 0)

    # ── 渲染视图 ──

    def view_with_entries(self, key: str, entries: Iterable[QueueEntry]) -> "object":
        """返回只含 ``entries`` 的克隆队列（用于历史压缩后的裁剪渲染）。

        克隆保留 max_size / bot 账号 / 权重等配置，因此 ``_build_role_messages``
        一类的渲染路径可以原样使用；队列窗口本身不受影响（调用方仍持有原队列）。
        """
        view = self.clone(key)
        bucket: Deque[QueueEntry] = deque(copy.deepcopy(list(entries)))
        view._get_or_create_queue(key)
        view._queues[key] = bucket
        view._message_counts[key] = sum(
            1
            for entry in bucket
            if entry.kind == QueueEntryType.MESSAGE and entry.message is not None
        )
        view._weighted_counts[key] = sum(float(entry.weight or 0.0) for entry in bucket)
        view._refresh_oldest_message_id(key)
        stats = view._stats.get(key)
        if stats is not None:
            newest = None
            for entry in bucket:
                if entry.kind == QueueEntryType.MESSAGE and entry.message is not None:
                    newest = entry.message.message_id
            stats.newest_message_id = newest
        return view
