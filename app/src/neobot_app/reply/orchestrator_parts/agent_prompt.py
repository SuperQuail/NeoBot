"""agent 模式首轮上下文：消息队列快照、提示词与初始消息。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from neobot_app.bot_accounts import bot_account_for_event
from neobot_app.prompt.assembly import assemble_initial_messages
from neobot_app.prompt.context import Scope
from neobot_app.reply.event import ReplyEvent, ReplyState
from .prompt_blocks import tail_round_messages
from .tool_text import _official_hidden_skill_names, _render_tool_package_index

if TYPE_CHECKING:
    from neobot_app.message.numbering import MessageNumbering
    from neobot_app.message.queue import MessageQueue


class AgentPromptMixin:

    #: 编号寄存器挂在这个属性上（按会话键持久，见 prompt/session_numbering.py）
    _SESSION_NUMBERING_ATTR = "_session_numbering_registry"
    #: 历史总结存储挂在这个属性上（测试可注入 tmp_path 隔离；名字与
    #: ``_history_summary_store()`` 方法区分开，避免实例属性把方法遮住）
    _HISTORY_SUMMARY_STORE_ATTR = "_history_summary_store_instance"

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
        """惰性取得历史总结的落盘存储（``<DATA_DIR>/chat_history/``）。

        纯代码写在 agent_prompt 里：agent 模式与 common 模式共用同一份实现，
        两边都是「管线重建点」。
        """
        from neobot_app.runtime.history_summary import HistorySummaryStore

        store = getattr(self, self._HISTORY_SUMMARY_STORE_ATTR, None)
        if store is None:
            store = HistorySummaryStore()
            setattr(self, self._HISTORY_SUMMARY_STORE_ATTR, store)
        return store

    def _history_compaction_settings(self) -> tuple[bool, int, float, int]:
        """读取历史压缩配置：返回 (开关, 阈值条数, 压缩比例, 目标字符数)。

        缺省值统一来自 schema（``_chat_default``），不在这里写第二份默认值；
        畸形值（0/负数/越界比例/非数值）一律回落默认。
        """
        from neobot_app.runtime.history_summary import (
            normalize_ratio,
            normalize_target_chars,
            normalize_threshold,
        )
        from .settings import _chat_default

        chat = getattr(getattr(self, "_config", None), "chat", None)
        enabled = getattr(chat, "history_compaction_enabled", None)
        if not isinstance(enabled, bool):
            enabled = bool(_chat_default("history_compaction_enabled"))
        return (
            enabled,
            normalize_threshold(
                getattr(chat, "history_compaction_threshold_messages", None)
            ),
            normalize_ratio(getattr(chat, "history_compaction_ratio", None)),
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

    async def _history_compaction_view(
        self, event: ReplyEvent, queue: MessageQueue, queue_key: str
    ) -> tuple[Any, str | None]:
        """管线重建点上的历史总结：返回 (渲染用队列视图, 要注入的历史总结文本)。

        - ``(None, None)``：本轮不做任何改动（配置关闭 / 队列替身 / 既无总结也无淘汰），
          调用方沿用原来的全量窗口渲染；
        - ``(view, summary)``：用 ``view`` 渲染聊天记录 —— 已被总结覆盖的条目摘掉、
          已淘汰但还没被覆盖的条目补回来；``summary`` 非空时作为
          ``<compacted-summary>`` 注入在 system 之后、聊天记录之前。

        触发条件、60%/40% 切分与总结长度上限见 ``runtime/history_summary.py``。
        任何异常（provider 抛错 / 落盘失败 / 内容畸形）都只记 warning：旧总结保留、
        消息照常渲染，绝不因压缩失败丢数据或卡住回复。
        """
        enabled, threshold, ratio, target_chars = self._history_compaction_settings()
        if not enabled or not str(queue_key or ""):
            return None, None
        if not callable(getattr(queue, "pending_evicted_entries", None)):
            # 队列替身（测试桩）：既没有淘汰缓冲也不做总结
            return None, None
        try:
            return await self._run_history_compaction(
                event,
                queue,
                queue_key,
                threshold=threshold,
                ratio=ratio,
                target_chars=target_chars,
            )
        except Exception as exc:  # 兜底：历史压缩绝不阻塞回复
            self._history_log(
                "warning",
                "历史总结处理异常，本轮跳过（消息照常渲染）",
                event="reply.history_compaction_error",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return self._history_compaction_fallback(queue, queue_key)

    def _history_compaction_fallback(self, queue: Any, queue_key: str) -> tuple[Any, str | None]:
        """异常兜底：本轮不压缩，但旧总结与已淘汰的条目照常带进渲染（消息不丢）。"""
        try:
            record = self._history_summary_store().load(queue_key)
            summary_text = record.summary if record is not None else None
            covered = set(record.covered_keys) if record is not None else set()
            pending = list(queue.pending_evicted_entries(queue_key))
            if not summary_text and not pending:
                return None, None
            ordered = self._history_ordered_entries(
                queue, pending, queue.entries(queue_key)
            )
            entries = [
                entry
                for identity, entry in ordered
                if identity not in covered or self._is_timestamp_entry(entry)
            ]
            return queue.view_with_entries(queue_key, entries), summary_text
        except Exception:
            return None, None

    async def _run_history_compaction(
        self,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_key: str,
        *,
        threshold: int,
        ratio: float,
        target_chars: int,
    ) -> tuple[Any, str | None]:
        """历史压缩主流程：读旧总结 → 定候选 → 触发就压缩 → 返回渲染视图。"""
        from neobot_app.runtime.history_summary import (
            merge_covered_keys,
            plan_history_compaction,
        )

        record = self._load_history_summary(event, queue_key)
        summary_text: str | None = record.summary if record is not None else None
        covered: set[str] = set(record.covered_keys) if record is not None else set()

        pending = list(queue.pending_evicted_entries(queue_key))
        # 早就被旧总结覆盖的淘汰条目没有压缩资格（也不该再渲染）：直接清出缓冲，
        # 否则它们会永久残留并把「有淘汰 → 触发压缩」一直顶成真。
        if pending and covered:
            queue.drop_evicted_entries(queue_key, covered)
            pending = list(queue.pending_evicted_entries(queue_key))

        ordered = self._history_ordered_entries(queue, pending, queue.entries(queue_key))
        backlog = [
            (identity, entry)
            for identity, entry in ordered
            if identity not in covered and not self._is_timestamp_entry(entry)
        ]
        eviction_pending = any(
            queue.entry_identity(entry) not in covered for entry in pending
        )
        plan = plan_history_compaction(
            total=len(backlog),
            ratio=ratio,
            threshold=threshold,
            eviction_pending=eviction_pending,
        )

        compacted_keys: list[str] = []
        dropped: set[str] = set(covered)
        if plan.triggered and plan.compress_count > 0:
            to_compact = backlog[: plan.compress_count]
            compacted_entries = [entry for _, entry in to_compact]
            new_summary = await self._summarize_history_entries(
                event,
                queue,
                queue_key,
                compacted_entries,
                previous=summary_text or "",
                target_chars=target_chars,
            )
            if new_summary:
                new_keys = [identity for identity, _ in to_compact]
                stored = self._store_history_summary(
                    event,
                    queue_key,
                    summary=new_summary,
                    covered_keys=merge_covered_keys(
                        record.covered_keys if record is not None else (), new_keys
                    ),
                    compacted=compacted_entries,
                    previous=record,
                )
                if stored is not None:
                    # 落盘成功才让「覆盖」生效：否则下次重建会重复压缩同一批消息
                    summary_text = new_summary
                    compacted_keys = new_keys
                    dropped |= set(new_keys)
                    queue.drop_evicted_entries(queue_key, new_keys)
            # 压缩失败：旧总结保留、dropped 不变 → 消息一条不少地照常渲染

        rendered_entries = [
            entry
            for identity, entry in ordered
            if identity not in dropped or self._is_timestamp_entry(entry)
        ]

        # 只有「有总结要注入 / 有被淘汰条目要补渲染」才需要换渲染视图，
        # 否则沿用调用方原来的全量窗口渲染（默认路径逐字节不变）。
        if not summary_text and not pending:
            return None, None
        view = queue.view_with_entries(queue_key, rendered_entries)
        if compacted_keys or summary_text:
            self._record_debug(
                "history_compaction_applied",
                event,
                queue_key=queue_key,
                injected_summary=bool(summary_text),
                summary_chars=len(summary_text or ""),
                compacted_messages=len(compacted_keys),
                rendered_messages=len(rendered_entries),
                pending_evicted=len(pending),
                lifetime_messages=queue.pushed_message_count(queue_key),
                target_chars=target_chars,
            )
        return view, summary_text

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
        """读取该会话持久化的历史总结；读盘失败当作没有（不影响回复）。"""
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

    async def _summarize_history_entries(
        self,
        event: ReplyEvent,
        queue: Any,
        queue_key: str,
        entries: list,
        *,
        previous: str,
        target_chars: int,
    ) -> str | None:
        """把待压缩条目渲染成 transcript 交给主 provider 压成总结；失败返回 None。"""
        from neobot_app.runtime.history_summary import summarize_history

        try:
            transcript = queue._entries_to_text(list(entries))
        except Exception as exc:
            self._history_log(
                "warning",
                "历史待压缩内容渲染失败，跳过压缩",
                event="reply.history_compaction_failed",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None
        if not str(transcript or "").strip():
            return None
        try:
            budget = float(self._get_model_response_timeout_seconds(event))
        except Exception:
            budget = 90.0
        summary = await summarize_history(
            getattr(self, "_provider", None),
            transcript=transcript,
            previous_summary=previous,
            target_chars=target_chars,
            timeout=max(15.0, min(90.0, budget)),
        )
        if not summary:
            self._history_log(
                "warning",
                "历史总结压缩失败，保留旧总结与全部消息",
                event="reply.history_compaction_failed",
                event_id=getattr(event, "event_id", None),
                queue_key=queue_key,
                compacted_messages=len(entries),
                target_chars=target_chars,
            )
        return summary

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
        """把新总结落盘（替换旧总结）；返回记录，落盘失败返回 None。"""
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
                "历史总结落盘失败，本轮不生效（消息照常渲染）",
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

        # 1.5 历史总结（history compaction）：消息量超过阈值、或队列已经开始淘汰旧消息时，
        #     把最早的 60% 消息连同上一份总结压成新总结落盘；被覆盖的消息不再渲染，
        #     未覆盖的 40% 照常渲染。**只在管线重建点算一次**，同一管线内不重复注入。
        history_view, history_summary = await self._history_compaction_view(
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
    ) -> tuple[int, bool, bool, int, int, set[str], set[str], dict[str, str], dict[str, int]] | None:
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
        group_lifespan = self._get_group_chat_reply_lifespan() if is_group else 0
        # 成本管线续用预算:基础寿命(默认5)耗尽后,若缓存命中后的继续成本
        # 低于重启管线的输入成本,可额外续用(默认20次),总寿命不超过 5+20
        cost_pipeline_extension_budget = (
            self._get_cost_pipeline_threshold()
            if is_group and group_lifespan > 0 and self._cost_pipeline_enabled()
            else 0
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
            group_lifespan,
            cost_pipeline_extension_budget,
            rendered_user_ids,
            compressed_tool_call_ids,
            tool_name_by_call_id,
            tool_failure_streak,
        )
