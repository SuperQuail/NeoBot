"""agent 模式首轮上下文：消息队列快照、提示词与初始消息。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from neobot_app.bot_accounts import bot_account_for_event
from neobot_app.prompt.assembly import assemble_initial_messages
from neobot_app.prompt.context import Scope
from neobot_app.reply.event import ReplyEvent, ReplyState
from ._runtime import asyncio
from .prompt_blocks import tail_round_messages
from .tool_text import _official_hidden_skill_names, _render_tool_package_index

if TYPE_CHECKING:
    from neobot_app.message.numbering import MessageNumbering
    from neobot_app.message.queue import MessageQueue


class AgentPromptMixin:

    #: 编号寄存器挂在这个属性上（按会话键持久，见 prompt/session_numbering.py）
    _SESSION_NUMBERING_ATTR = "_session_numbering_registry"
    #: 历史总结存储挂在这个属性上（进程内 dict，重启即丢；测试可注入替身；
    #: 名字与 ``_history_summary_store()`` 方法区分开，避免实例属性把方法遮住）
    _HISTORY_SUMMARY_STORE_ATTR = "_history_summary_store_instance"
    #: 后台历史压缩的在跑任务（按 queue_key 单飞，见 ``_schedule_history_compaction``）。
    #: 名字**不能**和 ``_history_compaction_tasks()`` 方法同名，否则实例属性会遮住
    #: 方法（或反过来让 getattr 拿到方法本身）。
    _HISTORY_COMPACTION_TASKS_ATTR = "_history_compaction_task_map"
    #: 后台历史压缩最近一次的状态（观测用，不参与决策）
    _HISTORY_COMPACTION_STATES_ATTR = "_history_compaction_state_map"

    def _session_numbering(self):
        """惰性取得会话编号寄存器（跨事件复用，编号只增不改）。"""
        from neobot_app.prompt.session_numbering import SessionNumberingRegistry

        registry = getattr(self, self._SESSION_NUMBERING_ATTR, None)
        if registry is None:
            registry = SessionNumberingRegistry()
            setattr(self, self._SESSION_NUMBERING_ATTR, registry)
        return registry

    # ── 历史总结（history compaction）───────────────────────────────

    def _history_summary_store(self):
        """惰性取得历史总结的进程内存储（重启即丢，见 ``runtime/history_summary.py``）。

        纯代码写在 agent_prompt 里：agent 模式与 common 模式共用同一份实现，
        两边都是「管线重建点」（重建点只读总结，压缩触发在管线销毁路径）。
        """
        from neobot_app.runtime.history_summary import HistorySummaryStore

        store = getattr(self, self._HISTORY_SUMMARY_STORE_ATTR, None)
        if store is None:
            store = HistorySummaryStore()
            setattr(self, self._HISTORY_SUMMARY_STORE_ATTR, store)
        return store

    def _history_compaction_settings(self) -> tuple[bool, int, int]:
        """读取历史压缩配置：返回 (开关, 保留条数, 目标字符数)。

        缺省值统一来自 schema（``_chat_default``），不在这里写第二份默认值；
        畸形值（0/负数/非数值）一律回落默认。
        """
        from neobot_app.runtime.history_summary import (
            normalize_keep_messages,
            normalize_target_chars,
        )
        from .settings import _chat_default

        chat = getattr(getattr(self, "_config", None), "chat", None)
        enabled = getattr(chat, "history_compaction_enabled", None)
        if not isinstance(enabled, bool):
            enabled = bool(_chat_default("history_compaction_enabled"))
        return (
            enabled,
            normalize_keep_messages(
                getattr(chat, "history_compaction_keep_messages", None)
            ),
            normalize_target_chars(
                getattr(chat, "history_compaction_target_chars", None)
            ),
        )

    def _history_log(self, level: str, message: str, **fields: Any) -> None:
        """历史压缩的日志出口：测试替身可能没有 logger，缺失时静默跳过。"""
        logger = getattr(self, "_logger", None)
        if logger is None:
            return
        getattr(logger, level, logger.info)(message, **fields)

    # ── 上下文窗口阈值策略（群聊 / 私聊 / 预热共用）──────────────────

    def _context_window_limit(self) -> int:
        """当前模型提供的上下文窗口大小（tokens）；未知返回 0。"""
        from neobot_app.runtime.context_limit import resolve_context_window

        return resolve_context_window(getattr(self, "_provider", None))

    def _context_tokens(self, messages: list[dict]) -> int:
        """估算消息列表的 token 数；优先使用编排器已有的估算实现（便于测试注入）。"""
        estimator = getattr(self, "_estimate_tokens", None)
        if callable(estimator):
            try:
                return int(estimator(messages))
            except Exception:  # noqa: BLE001 - 回退共享估算
                pass
        from neobot_app.runtime.context_limit import estimate_messages_tokens

        return estimate_messages_tokens(messages)

    def _persist_context_full_summary(
        self,
        event: Any,
        queue: Any,
        queue_key: str,
        summary: str,
    ) -> bool:
        """完整总结后把总结写进内存存储并覆盖当前全部队列条目（不保留原文）。"""
        if queue is None or not str(queue_key or ""):
            return False
        try:
            from neobot_app.runtime.history_summary import (
                build_record,
                max_message_id,
                merge_covered_keys,
            )

            pending = []
            getter = getattr(queue, "pending_evicted_entries", None)
            if callable(getter):
                pending = list(getter(queue_key) or ())
            window = list(queue.entries(queue_key) or ())
            all_entries = pending + window
            identities: list[str] = []
            for entry in all_entries:
                if self._is_timestamp_entry(entry):
                    continue
                identity_getter = getattr(queue, "entry_identity", None)
                identity = (
                    str(identity_getter(entry) or "")
                    if callable(identity_getter)
                    else ""
                )
                if identity:
                    identities.append(identity)
            previous = None
            load = getattr(self, "_load_history_summary", None)
            if callable(load):
                try:
                    previous = load(event, queue_key)
                except Exception:
                    previous = None
            covered = merge_covered_keys(
                getattr(previous, "covered_keys", ()) if previous is not None else (),
                identities,
            )
            record = build_record(
                queue_key=queue_key,
                summary=summary,
                covered_keys=covered,
                max_covered_message_id=max_message_id(all_entries),
                covered_count=len(covered),
            )
            store = None
            store_getter = getattr(self, "_history_summary_store", None)
            if callable(store_getter):
                store = store_getter()
            saved = bool(store.save(record)) if store is not None else False
            drop = getattr(queue, "drop_evicted_entries", None)
            if callable(drop) and identities:
                drop(queue_key, identities)
            return saved
        except Exception as exc:  # noqa: BLE001 - 持久化失败不影响当前回复
            self._history_log(
                "warning",
                "完整上下文总结写入失败",
                event="reply.context_limit_persist_failed",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return False

    async def _reset_agno_history_after_rewrite(
        self, queue_key: str, state: Any = None
    ) -> None:
        """上下文被压缩/剥 reasoning/完整总结后，清掉旧的 Agno 会话并重置水位线。"""
        if state is not None:
            try:
                setattr(state, "agno_sent_through", None)
            except Exception:  # noqa: BLE001 - 状态替身不强求可写
                pass
        if not str(queue_key or ""):
            return
        try:
            from neobot_app.reply.agno_adapter.session import (
                get_session_store,
                session_id_for,
            )

            store = get_session_store()
            if store.enabled:
                await store.clear_session(session_id_for(queue_key))
        except Exception as exc:  # noqa: BLE001 - 会话清理失败不阻塞回复
            self._history_log(
                "warning",
                "上下文重写后清理 Agno 会话失败",
                event="reply.context_limit_session_clear_failed",
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def _apply_context_limit(
        self,
        event: Any,
        messages: list[dict],
        *,
        queue: Any = None,
        queue_key: str = "",
        queue_copy: Any = None,
        persist_summary: bool = False,
        stage: str = "",
        state: Any = None,
    ) -> str:
        """按模型上下文窗口执行 80% / 60% 升级链；返回最终动作名。

        1. 占用 >=80%：用共享压缩（较早消息 → 检查点，保留最近 8 条）自动总结一次；
        2. 压缩后仍 >60%：移除上下文与队列历史里的全部 reasoning block；
        3. 仍 >60%：把全部聊天消息压成一条完整总结，不保留原始上下文。
        """
        from neobot_app.runtime.context_limit import (
            should_auto_summarize,
            should_drop_reasoning,
            strip_reasoning_blocks,
            strip_reasoning_from_queue,
        )

        window = self._context_window_limit()
        if window <= 0:
            return "unknown"
        tokens = self._context_tokens(messages)
        if not should_auto_summarize(tokens, window):
            return "ok"
        event_id = getattr(event, "event_id", None)
        self._history_log(
            "info",
            "上下文占用达到阈值，触发自动总结",
            event="reply.context_limit_summarize",
            event_id=event_id,
            queue_key=queue_key,
            stage=stage,
            tokens=tokens,
            context_window=window,
        )
        summary_text = ""
        compacted = None
        try:
            from neobot_app.runtime.compact import compact_messages

            compacted = await compact_messages(
                getattr(self, "_provider", None), messages, retain=8
            )
        except Exception as exc:  # noqa: BLE001 - 压缩失败继续按原上下文判定
            self._history_log(
                "warning",
                "上下文阈值自动总结失败，继续检查后续阈值",
                event="reply.context_limit_summarize_failed",
                event_id=event_id,
                queue_key=queue_key,
                stage=stage,
                error=f"{type(exc).__name__}: {exc}",
            )
        if compacted:
            messages[:] = compacted["messages"]
            await self._reset_agno_history_after_rewrite(queue_key, state)
            summary_text = str(compacted.get("summary") or "")
            if persist_summary and queue is not None and summary_text:
                self._persist_context_full_summary(
                    event, queue, queue_key, summary_text
                )
        tokens = self._context_tokens(messages)
        if not should_drop_reasoning(tokens, window):
            if event is not None:
                self._record_debug(
                    "context_limit_summarized",
                    event,
                    queue_key=queue_key,
                    context_stage=stage,
                    tokens=tokens,
                    context_window=window,
                )
            return "summarized"

        removed = strip_reasoning_blocks(messages)
        removed += strip_reasoning_from_queue(queue, queue_key)
        if queue_copy is not None and queue_copy is not queue:
            removed += strip_reasoning_from_queue(queue_copy, queue_key)
        if removed:
            await self._reset_agno_history_after_rewrite(queue_key, state)
        self._history_log(
            "info",
            "上下文压缩后仍超过 60%，丢弃全部 reasoning block",
            event="reply.context_limit_drop_reasoning",
            event_id=event_id,
            queue_key=queue_key,
            stage=stage,
            tokens=tokens,
            context_window=window,
            removed=removed,
        )
        tokens = self._context_tokens(messages)
        if not should_drop_reasoning(tokens, window):
            return "reasoning_dropped"

        full = None
        try:
            from neobot_app.runtime.compact import compact_all_messages

            full = await compact_all_messages(
                getattr(self, "_provider", None), messages
            )
        except Exception as exc:  # noqa: BLE001
            self._history_log(
                "warning",
                "上下文完整总结失败，保留当前上下文",
                event="reply.context_limit_full_summary_failed",
                event_id=event_id,
                queue_key=queue_key,
                stage=stage,
                error=f"{type(exc).__name__}: {exc}",
            )
        if not full:
            return "full_summary_failed"
        messages[:] = full["messages"]
        await self._reset_agno_history_after_rewrite(queue_key, state)
        full_summary = str(full.get("summary") or "")
        self._persist_context_full_summary(event, queue, queue_key, full_summary)
        self._history_log(
            "info",
            "丢弃 reasoning 后仍超过 60%，已完整总结全部聊天消息",
            event="reply.context_limit_full_summary",
            event_id=event_id,
            queue_key=queue_key,
            stage=stage,
            tokens=tokens,
            context_window=window,
            summary_chars=len(full_summary),
        )
        return "full_summary"

    async def apply_context_limit_after_warmup(
        self,
        queue: Any,
        queue_key: str,
        *,
        kind: str = "private",
    ) -> str:
        """私聊/群聊初次预热后检查模型上下文限制；超阈值直接触发一次总结。"""
        if getattr(self, "_closed", False):
            return "closed"
        try:
            from neobot_app.prompt.role_messages import build_role_messages

            role_messages = build_role_messages(queue, queue_key)
        except Exception as exc:  # noqa: BLE001 - 预热检查失败不影响后续消息
            self._history_log(
                "warning",
                "预热上下文估算失败，跳过阈值检查",
                event="reply.context_limit_warmup_failed",
                queue_key=queue_key,
                kind=kind,
                error=f"{type(exc).__name__}: {exc}",
            )
            return "error"
        messages: list[dict] = [{"role": "system", "content": ""}] + list(
            role_messages or ()
        )
        action = await self._apply_context_limit(
            None,
            messages,
            queue=queue,
            queue_key=queue_key,
            persist_summary=True,
            stage=f"{kind}_warmup",
        )
        if action not in ("ok", "unknown"):
            self._history_log(
                "info",
                "预热上下文阈值检查完成",
                event="reply.context_limit_warmup_checked",
                queue_key=queue_key,
                kind=kind,
                action=action,
            )
        return action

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
          ``summary`` 非空时作为 ``<compacted-summary>`` 注入在 system 之后、聊天记录之前。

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

    async def _run_history_compaction_task(
        self,
        event: ReplyEvent,
        queue: Any,
        queue_key: str,
        *,
        transcript: str,
        entries: list,
        identities: list[str],
        previous: str,
        previous_record: Any,
        target_chars: int,
    ) -> None:
        """后台压缩任务：调主 provider 生成总结 → 写进进程内存 → 清掉已覆盖的淘汰条目。

        - 成功：新总结写进内存存储（覆盖集合 = 旧覆盖 + 本批），状态 ``ok``；
        - 上游超时：状态 ``timeout``，旧总结与未覆盖条目一律保留；
        - 一般失败/畸形响应：状态 ``failed``，同样保留旧总结；
        - 被取消（关停）：状态 ``cancelled``，不写内存。

        这里不套任何本地超时：压缩能跑多久由模型 provider 自己的超时决定，只有
        provider 真的抛超时异常时才记 ``timeout``。
        """
        from neobot_app.runtime.history_summary import (
            COMPACTION_STATE_CANCELLED,
            COMPACTION_STATE_FAILED,
            COMPACTION_STATE_OK,
            COMPACTION_STATE_TIMEOUT,
            SUMMARY_STATUS_TIMEOUT,
            CompactionState,
            merge_covered_keys,
            summarize_history_attempt,
        )

        state = self._history_compaction_states().get(queue_key) or CompactionState(
            queue_key=queue_key
        )
        event_id = getattr(event, "event_id", None)
        try:
            outcome = await summarize_history_attempt(
                getattr(self, "_provider", None),
                transcript=transcript,
                previous_summary=previous,
                target_chars=target_chars,
            )
        except asyncio.CancelledError:
            state.state = COMPACTION_STATE_CANCELLED
            state.finished_at = time.time()
            self._set_history_compaction_state(state)
            self._history_log(
                "info",
                "后台历史压缩被取消（旧总结与未覆盖消息保留）",
                event="reply.history_compaction_cancelled",
                event_id=event_id,
                queue_key=queue_key,
                candidates=len(entries),
            )
            raise
        except Exception as exc:  # 兜底：任何异常都不该冒到事件循环
            self._finish_history_compaction(
                state,
                COMPACTION_STATE_FAILED,
                error=f"{type(exc).__name__}: {exc}",
                event_id=event_id,
                candidates=len(entries),
                target_chars=target_chars,
            )
            return

        if outcome.summary is None:
            timed_out = outcome.status == SUMMARY_STATUS_TIMEOUT
            self._finish_history_compaction(
                state,
                COMPACTION_STATE_TIMEOUT if timed_out else COMPACTION_STATE_FAILED,
                error=outcome.error,
                event_id=event_id,
                candidates=len(entries),
                target_chars=target_chars,
                timed_out=timed_out,
            )
            return

        stored = self._store_history_summary(
            event,
            queue_key,
            summary=outcome.summary,
            covered_keys=merge_covered_keys(
                previous_record.covered_keys if previous_record is not None else (),
                identities,
            ),
            compacted=entries,
            previous=previous_record,
        )
        if stored is None:
            self._finish_history_compaction(
                state,
                COMPACTION_STATE_FAILED,
                error="store rejected summary",
                event_id=event_id,
                candidates=len(entries),
                target_chars=target_chars,
            )
            return

        # 写入成功才让「覆盖」生效：这批条目从淘汰缓冲里清掉，旧总结被新总结替换
        try:
            queue.drop_evicted_entries(queue_key, identities)
        except Exception as exc:  # 缓冲清理失败不影响已经生效的总结
            self._history_log(
                "warning",
                "历史总结已更新，但清理淘汰缓冲失败",
                event="reply.history_compaction_error",
                event_id=event_id,
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
        state.state = COMPACTION_STATE_OK
        state.covered = len(stored.covered_keys)
        state.summary_chars = len(stored.summary)
        state.error = ""
        state.finished_at = time.time()
        self._set_history_compaction_state(state)
        self._record_debug(
            "history_compaction_applied",
            event,
            queue_key=queue_key,
            summary_chars=len(stored.summary),
            compacted_messages=len(entries),
            covered_messages=len(stored.covered_keys),
            candidates=len(entries),
            target_chars=target_chars,
            used_previous_summary=bool(previous),
            state=state.state,
        )

    def _finish_history_compaction(
        self,
        state: Any,
        status: str,
        *,
        error: str = "",
        event_id: Any = None,
        candidates: int = 0,
        target_chars: int = 0,
        timed_out: bool = False,
    ) -> None:
        """记下失败/超时状态：旧总结与未覆盖条目保持不变，只留日志与状态。"""
        state.state = status
        state.error = str(error or "")
        state.finished_at = time.time()
        self._set_history_compaction_state(state)
        self._history_log(
            "warning",
            "历史总结上游超时，保留旧总结与全部消息" if timed_out else "历史总结压缩失败，保留旧总结与全部消息",
            event=(
                "reply.history_compaction_timeout"
                if timed_out
                else "reply.history_compaction_failed"
            ),
            event_id=event_id,
            queue_key=state.queue_key,
            candidates=candidates,
            target_chars=target_chars,
            state=status,
            error=state.error,
        )

    def _set_history_compaction_state(self, state: Any) -> None:
        self._history_compaction_states()[state.queue_key] = state

    def _history_transcript(
        self, event: ReplyEvent, queue: Any, queue_key: str, entries: list
    ) -> str:
        """把待压缩条目渲染成 transcript（同步、纯字符串操作，失败返回空串）。

        以 ``verbose_tools=True`` 渲染：这批条目马上要被压进总结、随后不再渲染，所以
        工具调用的**工具名 / 成功失败 / arguments / result** 与那轮 assistant 的
        **思考内容**都要跟着进总结（每条按 ``SUMMARY_*_MAX_CHARS`` 限长，见
        ``message/queue_parts/text.py``）。最近 ``history_compaction_keep_messages``
        （默认 200）条根本不在这批里 —— 它们的原文原样留在重建的角色消息里。
        """
        try:
            transcript = queue._entries_to_text(list(entries), verbose_tools=True)
        except Exception as exc:
            self._history_log(
                "warning",
                "历史待压缩内容渲染失败，跳过压缩",
                event="reply.history_compaction_failed",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return ""
        return str(transcript or "").strip()

    @staticmethod
    def _is_timestamp_entry(entry: Any) -> bool:
        from neobot_app.message.queue import QueueEntryType

        return getattr(entry, "kind", None) == QueueEntryType.TIMESTAMP

    @staticmethod
    def _history_ordered_entries(
        queue: Any,
        pending: list,
        window: list,
    ) -> list[tuple[str, Any]]:
        """全量条目序列：淘汰缓冲（更旧）+ 队列窗口（更新），最旧在前。

        按身份去重（同一 message_id 被重新入队时取较新的版本）；dict 的插入顺序
        保证首次出现的位置不变 —— 队列窗口空出来的位置由淘汰缓冲补在最前面。
        """
        ordered: dict[str, Any] = {}
        for entry in [*pending, *window]:
            identity = queue.entry_identity(entry)
            if identity:
                ordered[identity] = entry
        return list(ordered.items())

    def _load_history_summary(self, event: ReplyEvent, queue_key: str):
        """读取该会话当前生效的历史总结（进程内存）；读取异常当作没有（不影响回复）。"""
        try:
            return self._history_summary_store().load(queue_key)
        except Exception as exc:
            self._history_log(
                "warning",
                "读取历史总结失败，按无总结处理",
                event="reply.history_compaction_error",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None

    def _store_history_summary(
        self,
        event: ReplyEvent,
        queue_key: str,
        *,
        summary: str,
        covered_keys: Any,
        compacted: list,
        previous: Any,
    ):
        """把新总结写进进程内存（替换旧总结）；返回记录，写入失败返回 None。"""
        from neobot_app.runtime.history_summary import build_record, max_message_id

        previous_max = getattr(previous, "max_covered_message_id", None)
        new_max = max_message_id(compacted)
        if previous_max is not None and new_max is not None:
            watermark = max(previous_max, new_max)
        else:
            watermark = previous_max if new_max is None else new_max
        record = build_record(
            queue_key=queue_key,
            summary=summary,
            covered_keys=covered_keys,
            max_covered_message_id=watermark,
            covered_count=len(covered_keys),
        )
        try:
            saved = self._history_summary_store().save(record)
        except Exception as exc:
            saved = False
            error = f"{type(exc).__name__}: {exc}"
        else:
            error = ""
        if not saved:
            self._history_log(
                "warning",
                "历史总结写入内存失败，本轮不生效（消息照常渲染）",
                event="reply.history_compaction_failed",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=error or "save returned False",
            )
            return None
        self._history_log(
            "info",
            "历史总结已更新",
            event="reply.history_compacted",
            event_id=getattr(event, "event_id", None),
            queue_key=queue_key,
            compacted_messages=len(compacted),
            covered_messages=len(covered_keys),
            summary_chars=len(summary),
            max_covered_message_id=watermark,
        )
        return record

    async def _prepare_agent_messages(
        self, event: ReplyEvent, queue: MessageQueue, queue_key: str
    ) -> tuple[MessageNumbering, MessageQueue, list[dict], str, set[str] | None, bool]:
        """构建本轮 agent 的提示词与初始消息，返回后续步骤共用的上下文。

        **这是 agent 模式的管线重建点**：只有在这里才重新取一份
        「system + 聊天记录 + 尾部上下文」快照；同一管线挂起恢复/多轮工具调用
        期间只在末尾追加新消息，旧前缀逐字节不变。
        """
        from neobot_app.prompt.session_numbering import window_message_ids

        # 带上本次事件的机器人账号：wait/增量注入等文本渲染路径需要判断
        # 「这条是不是我自己发的」，以免把自己的历史发言渲染成
        # 「编号: 发送者: 正文」再次示范脏格式。双通道下每个通道号不同，
        # 取事件级账号，不能读 config.bot.account 的单值。
        #
        # 编号按会话持久：每次新建会从 1 重排，队列窗口一滑动（上限 200 条，
        # 活跃群几分钟就滚一次）历史里所有行的编号整体平移，旧历史行的文本全变。
        numbering = self._session_numbering().numbering_for(
            queue_key,
            bot_account=bot_account_for_event(event, self._config) or None,
            queue=queue,
        )

        # 1. 克隆消息队列
        queue_copy = queue.clone(queue_key)
        # 编号映射只保留窗口内的消息：窗口外的消息已经不在聊天记录里了，裁掉可避免
        # 长跑进程无限涨；``_next_number`` 不回退，窗口内消息的编号保持不变。
        self._session_numbering().retain(
            queue_key, window_message_ids(queue_copy, queue_key)
        )

        # 1.5 历史总结（history compaction）：**重建点只读不压**。读出该会话当前
        #     生效的内存总结（压缩是上一次管线静默超时销毁时在后台压出来的），据此
        #     渲染本轮：被总结覆盖的消息摘掉、已淘汰但还没被覆盖的条目补回来（最新
        #     200 条原始消息因此原样保留），总结以 <compacted-summary> 注入在 system
        #     之后、聊天记录之前。压缩触发点在管线销毁路径，见
        #     ``_schedule_history_compaction``。**只在管线重建点做一次**。
        history_view, history_summary = self._history_compaction_view(
            event, queue, queue_key
        )
        render_queue = history_view if history_view is not None else queue_copy

        # 2. 构建角色消息(聊天记录拆分为真实 user/assistant 消息,先于 system
        #    构建以填充消息编号映射)与 system 提示词(不含聊天记录)。
        #    每轮会变的上下文(群档案/群友信息/印象)由 builder 渲染成 user 块,
        #    作为**尾部上下文**追加在聊天记录之后 —— 不是 system 之后、历史之前。
        last_reply_message_id, all_new = self._resolve_last_reply(queue, queue_key)
        role_messages = await self._build_role_messages(
            event,
            render_queue,
            queue_key,
            numbering=numbering,
            last_reply_message_id=last_reply_message_id,
            all_new=all_new,
        )
        context_messages: list[dict[str, str]] = []

        # 注入匹配的 Markdown 技能（插件 SKILL.md）：先完成匹配与 allowed-tools 判定，
        # 供后续表情包搜索提示引用（限制激活时 search_custom_emoji 已被过滤）
        matched_skills: list[Any] = []
        if self._markdown_skills is not None:
            matched = self._match_markdown_skills(queue_copy, queue_key)
            if matched:
                matched_skills = list(matched)

        # allowed-tools 白名单：仅当本轮所有命中技能都声明了非空 allowed-tools 时才限制
        # 工具集，限制集为这些声明的并集；任一命中技能未声明（或声明为空）则不限制
        # （传 None，避免未声明技能的工具被其他技能的声明误伤）
        allowed_tools: set[str] | None = None
        if matched_skills:
            declared = [
                set(getattr(skill, "allowed_tools", None) or ())
                for skill in matched_skills
            ]
            if all(declared):
                union: set[str] = set()
                for tools in declared:
                    union.update(tools)
                allowed_tools = union

        # 表情包列表不再注入提示词:它按使用次数排序且带"已用N次",每次发出表情包都会
        # 改变 system 前缀,让整段缓存失效。改为按需工具 list_emojis / search_custom_emoji。

        # 本轮独有的 system 块文本先备好，交给 _build_prompt 按注册表顺序追加。
        round_dynamic: dict[str, str] = {}
        # 注入 Skill 操作说明(一行摘要;完整说明用 skills__view_instructions 按需查看)
        if self._skill_manager is not None:
            official_platform = self._is_official_platform(event)
            # 当前模型用不上的视觉技能 / 官方通道整包不可用的技能都不进索引
            hidden_skills: set[str] = {
                "image_parse"
                if getattr(self._provider, "native_vision", False) is True
                else "image_context"
            }
            if official_platform:
                hidden_skills.update(_official_hidden_skill_names(self._skill_manager))
            skill_instructions = self._skill_manager.get_instructions(hidden=hidden_skills)
            if skill_instructions:
                round_dynamic["skill_instructions"] = skill_instructions
                package_index = _render_tool_package_index(
                    self._skill_manager,
                    prompt_store=self._prompt_store,
                    official_platform=official_platform,
                )
                if package_index:
                    round_dynamic["tool_package_index"] = package_index

        # 注入匹配的 Markdown 技能（插件 SKILL.md）
        if matched_skills:
            round_dynamic["available_skills"] = self._render_skills(matched_skills)

        # 限制说明（与 <可用技能> 相邻追加）
        if allowed_tools is not None:
            round_dynamic["allowed_tools"] = ", ".join(sorted(allowed_tools))

        # 原生视觉说明属于稳定内容:放进 system 提示词(跨管线逐字节相同、可缓存),
        # 不再作为对话末尾的 user 消息(那个位置随历史长度变化,永远命中不了缓存)
        native_vision_active = getattr(self._provider, "native_vision", False) is True

        prompt = await self._build_prompt(
            event,
            queue_copy,
            queue_key,
            numbering=numbering,
            last_reply_message_id=last_reply_message_id,
            all_new=all_new,
            context_blocks=context_messages,
            agent_mode=True,
            dynamic=round_dynamic,
            features={"native_vision": native_vision_active},
        )
        self._record_flow_prompt(event, queue_key, prompt)
        self._record_debug("prompt_built", event, queue_key=queue_key, prompt=prompt)

        # 3. 准备消息列表：system → 聊天记录 → 尾部上下文 → 后台通知。
        #    本轮变化的动态块（@ 提示 / 技能索引 / 允许工具）作为尾部追加，
        #    绝不进 system：system 是第 0 条，变一个字节整条前缀缓存就没了。
        event.transition(ReplyState.GENERATING)
        tail_context: list[dict[str, str]] = list(context_messages)
        tail_context.extend(tail_round_messages(
            self,
            scope=Scope.GROUP
            if event.conversation_ref is not None
            and event.conversation_ref.kind == "group"
            else Scope.PRIVATE,
            dynamic={
                **round_dynamic,
                # 与 _build_prompt 同一判定：只有被 @ 的那一轮出现优先级提示
                "at_mention": bool(round_dynamic.get("at_mention"))
                or self._is_at_mentioned_event(event),
            },
            features={
                "agent_mode": True,
                "native_vision": native_vision_active,
                "official_platform": self._is_official_platform(event),
            },
        ))
        messages: list[dict] = assemble_initial_messages(
            system=prompt,
            history=role_messages,
            tail_context=tail_context,
            history_summary=history_summary,
        )
        if self._take_unsent_marker(event):
            appended = self._append_block(
                messages,
                "prev_no_tool_call_reminder",
                dynamic={"prev_no_tool_call_reminder": True},
            )
            if appended:
                self._record_debug(
                    "prev_no_tool_call_reminder",
                    event,
                    queue_key=queue_key,
                    injected=True,
                )
            else:
                self._logger.warning(
                    "prev_no_tool_call_reminder 未注入（分区关闭或渲染为空），保留跨轮标记",
                    event_id=event.event_id,
                    queue_key=queue_key,
                )
        if tail_context:
            self._record_debug(
                "chat_context_injected",
                event,
                queue_key=queue_key,
                injected_count=len(tail_context),
            )
        if event.background_content:
            messages.append({"role": "user", "content": event.background_content})
            _bg_kind = event.conversation_ref.kind if event.conversation_ref else ""
            _bg_id = event.conversation_ref.id if event.conversation_ref else ""
            self._logger.info(
                "orchestrator 注入后台通知（新管线初始消息）",
                event_id=event.event_id,
                pipeline_key=f"{_bg_kind}:{_bg_id}",
                notification_preview=event.background_content[:120],
            )
            self._record_debug(
                "background_notification_injected_initial",
                event,
                queue_key=queue_key,
                notification=event.background_content[:200],
            )
        return (
            numbering,
            queue_copy,
            messages,
            prompt,
            allowed_tools,
            native_vision_active,
        )

    async def _agent_prepare_loop_state(
        self,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
    ) -> tuple[int, bool, bool, set[str], set[str], dict[str, str], dict[str, int]] | None:
        """首轮循环前的状态准备；返回 None 表示 pre-reply 钩子已直接发送并结束。"""
        # 5. Agent 循环（外层 while 支持私聊连续会话）
        max_iterations = self._get_agent_max_iterations()
        is_private = (
            event.conversation_ref is not None
            and event.conversation_ref.kind == "private"
        )
        is_group = (
            event.conversation_ref is not None
            and event.conversation_ref.kind == "group"
        )

        # 记录已渲染的群成员用户ID，用于挂起恢复时补充新成员档案
        rendered_user_ids: set[str] = set()
        if is_group:
            from neobot_app.message.queue import QueueEntryType as _QET

            for entry in queue_copy.entries(queue_key):
                if entry.kind == _QET.MESSAGE and entry.message is not None:
                    uid = getattr(entry.message, "user_id", None)
                    if uid is not None:
                        rendered_user_ids.add(str(uid))

        # pre-reply hooks：可短路跳过 Agent 循环，直接用返回文本发送
        pre_hook_text = await self._apply_pre_reply_hooks(event)
        if pre_hook_text is not None:
            event.generated_text = pre_hook_text
            self._record_debug(
                "reply_generated", event, queue_key=queue_key, reply_text=pre_hook_text
            )
            before_message_id = queue.get_last_message_id(queue_key)
            delivered = await self._send_reply(
                event,
                pre_hook_text,
                self_sent=self._self_sent_sink(queue, queue_copy, queue_key),
            )
            if delivered is not False:
                self._clear_unsent_marker(event)
            if delivered is not False:
                self._record_reply_delivered(
                    event, queue, queue_key, before_message_id=before_message_id
                )
            return None

        # 工具输出压缩状态:已压缩的 tool_call_id 与调用名映射(压缩只改内容,
        # 不动消息顺序,assistant.tool_calls 与结果消息始终配对)
        compressed_tool_call_ids: set[str] = set()
        tool_name_by_call_id: dict[str, str] = {}
        #: 工具失败指纹 -> 连续失败次数；成功一次即清零。
        tool_failure_streak: dict[str, int] = {}
        return (
            max_iterations,
            is_private,
            is_group,
            rendered_user_ids,
            compressed_tool_call_ids,
            tool_name_by_call_id,
            tool_failure_streak,
        )
