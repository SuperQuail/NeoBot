"""Agent 历史压缩：总结视图、后台调度与单飞任务收尾（AgentPromptMixin 的历史片段）。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ._runtime import asyncio

if TYPE_CHECKING:
    from neobot_app.message.queue import MessageQueue
    from neobot_app.reply.event import ReplyEvent


class AgentHistoryMixin:
    def _history_compaction_tasks(self) -> dict[str, Any]:
        """该编排器在跑的后台历史压缩任务：queue_key -> Task（单飞依据）。"""
        tasks = getattr(self, self._HISTORY_COMPACTION_TASKS_ATTR, None)
        if tasks is None:
            tasks = {}
            setattr(self, self._HISTORY_COMPACTION_TASKS_ATTR, tasks)
        return tasks

    def _history_compaction_states(self) -> dict[str, Any]:
        """每个会话最近一次后台压缩的状态：queue_key -> CompactionState。"""
        states = getattr(self, self._HISTORY_COMPACTION_STATES_ATTR, None)
        if states is None:
            states = {}
            setattr(self, self._HISTORY_COMPACTION_STATES_ATTR, states)
        return states

    def history_compaction_state(self, queue_key: str) -> Any:
        """该会话最近一次后台历史压缩的状态（观测/面板用；没跑过返回 None）。"""
        return self._history_compaction_states().get(str(queue_key or ""))

    def history_compaction_running(self, queue_key: str) -> bool:
        """该会话是否有后台压缩正在跑（单飞判定，不依赖状态字段）。"""
        task = self._history_compaction_tasks().get(str(queue_key or ""))
        return task is not None and not task.done()

    def _history_compaction_view(
        self, event: ReplyEvent, queue: MessageQueue, queue_key: str
    ) -> tuple[Any, str | None]:
        """管线重建点上的历史总结：返回 (渲染用队列视图, 要注入的历史总结文本)。

        **只读、只渲染，绝不在这里启动压缩**（压缩的唯一触发点是管线静默超时销毁
        路径，见 ``_schedule_history_compaction``）：

        - ``(None, None)``：本轮不做任何改动（配置关闭 / 队列替身 / 既无总结也无淘汰），
          调用方沿用原来的全量窗口渲染；
        - ``(view, summary)``：用 ``view`` 渲染聊天记录 —— 已被总结覆盖的条目摘掉、
          已淘汰但还没被覆盖的条目补回来（最新 ``keep_messages`` 条因此原样保留）；
          ``summary`` 非空时作为 ``<compacted-summary>`` 注入在聊天记录之后、尾部上下文
          之前（见 ``prompt/assembly.py`` 的装配顺序）。

        总结存在**进程内存**里：后台压缩写完之后，**下一次重建**读到的就是新总结，
        提示词随之重新组装；这一轮回复里正在用的上下文不受影响。
        任何异常都只记 warning 并回落默认渲染：消息一条不丢，也绝不卡住回复。
        """
        enabled, _keep, _target_chars = self._history_compaction_settings()
        if not enabled or not str(queue_key or ""):
            return None, None
        if not callable(getattr(queue, "pending_evicted_entries", None)):
            # 队列替身（测试桩）：既没有淘汰缓冲也没人做过总结
            return None, None
        try:
            record = self._load_history_summary(event, queue_key)
            summary_text: str | None = record.summary if record is not None else None
            covered: set[str] = set(record.covered_keys) if record is not None else set()

            pending = list(queue.pending_evicted_entries(queue_key))
            # 早就被总结覆盖的淘汰条目不该再渲染，也没必要留在缓冲里占内存
            if pending and covered:
                queue.drop_evicted_entries(queue_key, covered)
                pending = list(queue.pending_evicted_entries(queue_key))

            ordered = self._history_ordered_entries(
                queue, pending, queue.entries(queue_key)
            )
            rendered_entries = [
                entry
                for identity, entry in ordered
                if identity not in covered or self._is_timestamp_entry(entry)
            ]

            # 只有「有总结要注入 / 有被淘汰条目要补渲染」才需要换渲染视图，
            # 否则沿用调用方原来的全量窗口渲染（默认路径逐字节不变）。
            if not summary_text and not pending:
                return None, None
            view = queue.view_with_entries(queue_key, rendered_entries)
            self._record_debug(
                "history_compaction_view",
                event,
                queue_key=queue_key,
                injected_summary=bool(summary_text),
                summary_chars=len(summary_text or ""),
                rendered_messages=len(rendered_entries),
                pending_evicted=len(pending),
                covered_messages=len(covered),
                lifetime_messages=queue.pushed_message_count(queue_key),
            )
            return view, summary_text
        except Exception as exc:  # 兜底：历史总结绝不阻塞回复
            self._history_log(
                "warning",
                "历史总结读取异常，本轮跳过（消息照常渲染）",
                event="reply.history_compaction_error",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None, None

    def _schedule_history_compaction(
        self, event: ReplyEvent, queue: Any, queue_key: str
    ) -> bool:
        """管线**即将销毁**时非阻塞地安排一次后台历史压缩；返回是否真的启动了。

        唯一调用点是 ``agent_pipeline._agent_group_pipeline_tail`` /
        ``_agent_private_pipeline_tail`` 的静默超时销毁路径（挂起等待返回空、函数
        返回 False 之前）。这里同步做完所有决策（读旧总结 → 取未覆盖候选 → 算要压
        哪几条 → 渲染 transcript），真正的 provider 调用交给后台任务：

        - **不阻塞销毁**：本方法是同步函数，不 await 压缩，销毁与下一条消息的重建
          立刻继续；
        - **按 queue_key 单飞**：同一会话已有压缩在跑就不再启动；
        - **异常/取消吞掉只记日志**：压缩失败绝不影响销毁、回复或关停。
        """
        try:
            return self._start_history_compaction(event, queue, queue_key)
        except Exception as exc:  # 兜底：调度失败只是少压一次，消息与旧总结都在
            self._history_log(
                "warning",
                "历史总结调度异常，本次不压缩（消息与旧总结保留）",
                event="reply.history_compaction_error",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return False

    def _start_history_compaction(
        self,
        event: ReplyEvent,
        queue: Any,
        queue_key: str,
    ) -> bool:
        """按 queue_key 单飞地启动一次后台压缩；返回是否真的启动了。

        候选是「全部未覆盖条目（淘汰缓冲 + 队列窗口，按身份去重、排除时间戳条目）」
        里最早的那批：未覆盖总数 <= ``history_compaction_keep_messages``（默认 200）
        就不触发；否则压最早的 ``总数 - 200`` 条，最新的 200 条原样留着。

        transcript 在这里同步渲染（纯字符串操作），provider 调用在后台任务里；
        compact 期间新来的消息不在候选里、也不会被覆盖，下一次销毁时重新按「未覆盖」
        算候选，消息不丢。
        """
        from neobot_app.runtime.history_summary import (
            COMPACTION_STATE_RUNNING,
            CompactionState,
            plan_history_compaction,
        )

        enabled, keep, target_chars = self._history_compaction_settings()
        if not enabled or not str(queue_key or ""):
            return False
        if getattr(self, "_closed", False):
            return False
        if not callable(getattr(queue, "pending_evicted_entries", None)):
            return False
        tasks = self._history_compaction_tasks()
        running = tasks.get(queue_key)
        if running is not None and not running.done():
            # 单飞：同一会话已有压缩在跑，这一次销毁不再重复启动
            self._history_log(
                "debug",
                "历史总结已在后台压缩，本次不重复启动",
                event="reply.history_compaction_busy",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
            )
            return False

        record = self._load_history_summary(event, queue_key)
        previous = record.summary if record is not None else ""
        covered: set[str] = set(record.covered_keys) if record is not None else set()
        pending = list(queue.pending_evicted_entries(queue_key))
        if pending and covered:
            queue.drop_evicted_entries(queue_key, covered)
            pending = list(queue.pending_evicted_entries(queue_key))

        ordered = self._history_ordered_entries(queue, pending, queue.entries(queue_key))
        backlog = [
            (identity, entry)
            for identity, entry in ordered
            if identity not in covered and not self._is_timestamp_entry(entry)
        ]
        plan = plan_history_compaction(total=len(backlog), keep_recent=keep)
        if not plan.triggered or plan.compress_count <= 0:
            return False

        to_compact = backlog[: plan.compress_count]
        entries = [entry for _, entry in to_compact]
        identities = [identity for identity, _ in to_compact]
        transcript = self._history_transcript(event, queue, queue_key, entries)
        if not transcript:
            return False

        state = CompactionState(
            queue_key=queue_key,
            state=COMPACTION_STATE_RUNNING,
            candidates=len(entries),
            started_at=time.time(),
        )
        self._history_compaction_states()[queue_key] = state
        task = asyncio.create_task(
            self._run_history_compaction_task(
                event,
                queue,
                queue_key,
                transcript=transcript,
                entries=entries,
                identities=identities,
                previous=previous,
                previous_record=record,
                target_chars=target_chars,
            ),
            name=f"history_compaction:{queue_key}",
        )
        tasks[queue_key] = task
        # 交回 Orchestrator 的回调任务集合：关停时统一取消，未完成也不影响退出
        callbacks = getattr(self, "_callback_tasks", None)
        if isinstance(callbacks, set):
            callbacks.add(task)
        task.add_done_callback(
            lambda done, key=queue_key: self._history_compaction_task_done(key, done)
        )
        self._history_log(
            "info",
            "历史总结转入后台压缩",
            event="reply.history_compaction_scheduled",
            event_id=getattr(event, "event_id", None),
            queue_key=queue_key,
            candidates=len(entries),
            keep_messages=plan.keep_recent,
            total_backlog=plan.total,
            target_chars=target_chars,
        )
        return True

    def _history_compaction_task_done(self, queue_key: str, task: Any) -> None:
        """后台任务收尾：摘掉登记项并吃掉异常（压缩失败绝不影响回复/关停）。"""
        tasks = self._history_compaction_tasks()
        if tasks.get(queue_key) is task:
            tasks.pop(queue_key, None)
        callbacks = getattr(self, "_callback_tasks", None)
        if isinstance(callbacks, set):
            callbacks.discard(task)
        try:
            exc = task.exception()
        except BaseException as err:  # 取消：关停路径上的正常结果
            exc = err
        if exc is None or isinstance(exc, asyncio.CancelledError):
            return
        self._history_log(
            "warning",
            "后台历史压缩任务异常退出（旧总结与未覆盖消息保留）",
            event="reply.history_compaction_error",
            queue_key=queue_key,
            error=f"{type(exc).__name__}: {exc}",
        )

