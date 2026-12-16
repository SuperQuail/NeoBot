"""agent 回复管线主循环。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.prompt.composer import RuntimeState
from ._runtime import monotonic_seconds
from .agent_state import AgentLoopState

if TYPE_CHECKING:
    from neobot_app.message.queue import MessageQueue


class AgentLoopMixin:

    async def _run_agent_mode_inner(
        self,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_key: str,
        *,
        silent_timeout: float,
        reset_silent_deadline: Callable[[float], None],
        silent_remaining: Callable[[], float | None],
        cancel_for_silence: Callable[[str], None],
    ) -> None:
        (
            numbering,
            queue_copy,
            messages,
            prompt,
            allowed_tools,
            native_vision_active,
        ) = await self._prepare_agent_messages(event, queue, queue_key)
        state = AgentLoopState()
        conv_kind, conv_id, current_user_id = self._agent_conversation_ids(event)
        reply_toolset, tools, vision_context, default_image_loader = (
            await self._build_agent_toolset(
                event=event,
                queue=queue,
                queue_copy=queue_copy,
                queue_key=queue_key,
                prompt=prompt,
                messages=messages,
                allowed_tools=allowed_tools,
                numbering=numbering,
                conv_kind=conv_kind,
                conv_id=conv_id,
                current_user_id=current_user_id,
                state=state,
            )
        )
        # 5. Agent 循环（外层 while 支持私聊连续会话）
        loop_context = await self._agent_prepare_loop_state(
            event, queue, queue_copy, queue_key
        )
        if loop_context is None:
            return
        (
            max_iterations,
            is_private,
            is_group,
            # 管线寿命与成本续用预算已废弃（配置键也已删除，见 0.11.7 迁移）：
            # 管线只按挂起静默超时重建，这里不再有寿命相关的返回值。
            rendered_user_ids,
            compressed_tool_call_ids,
            tool_name_by_call_id,
            tool_failure_streak,
        ) = loop_context
        state.is_group = is_group
        state.rendered_user_ids = rendered_user_ids
        state.previous_entries = queue_copy.entries(queue_key)
        # 用户档案/好感度基线：管线重建时记录一次，之后每 2 小时 diff。
        await self._init_user_context_snapshot(event, queue_copy, queue_key, state)
        # 时间上下文的「上一条模型可见消息」基线：管线重建时取队列里最新一条的时间
        # （取不到就留 None，首次注入的经过时长会写成 unavailable）。
        state.note_model_visible_entries(state.previous_entries)
        round_index = 0
        while True:
            # 需要重新构建/续用提示词的新一轮:把较早的工具返回压缩,
            # 只保留最近 N 条完整内容,控制上下文成本
            if round_index > 0:
                self._compress_stale_tool_results(
                    messages,
                    compressed_tool_call_ids,
                    tool_name_by_call_id,
                    event=event,
                    queue_key=queue_key,
                )
            round_index += 1
            # 时间上下文：回合（turn）每进入一轮外层循环 +1，同回合内的经过时长
            # 基线随之清空（下一步若能注入会退回「上一条模型可见消息」）。
            state.time_context_turn += 1
            state.time_context_turn_injected_at = None
            state.reply_sent = False
            state.cancelled = False
            # 本次激活的注入状态（防重复块只发一次、terminal 块顺序由组合器保证）
            injection_state = RuntimeState()
            # 沉默提醒记录器:轮次归零、阶梯阈值取首次值、时间基准从本轮开始
            (
                _nudge_enabled,
                nudge_first_rounds,
                nudge_repeat_rounds,
                nudge_seconds,
                _nudge_max,
            ) = self._get_silent_nudge_settings()
            agno_reminded = False
            nudge_rounds = 0
            nudge_emitted = 0
            nudge_next_at = nudge_first_rounds
            nudge_deadline = monotonic_seconds() + nudge_seconds

            vision_fallback_bonus = False
            for iteration in range(max_iterations + 1):
                if iteration >= max_iterations and not vision_fallback_bonus:
                    break
                keep_going, native_vision_active, tools = await self._agent_pre_model_check(
                    iteration=iteration,
                    event=event,
                    queue_key=queue_key,
                    messages=messages,
                    native_vision_active=native_vision_active,
                    tools=tools,
                    reply_toolset=reply_toolset,
                )
                if not keep_going:
                    return
                pipeline_key = f"{conv_kind}:{conv_id}"
                notification_text = await self._poll_background_notifications(
                    pipeline_key
                )
                if notification_text:
                    messages.append({"role": "user", "content": notification_text})
                    state.note_model_visible_message()
                    self._logger.info(
                        "orchestrator 注入通知到消息列表",
                        event_id=event.event_id,
                        pipeline_key=pipeline_key,
                        iteration=iteration,
                        notification_preview=notification_text[:120],
                    )
                    self._record_debug(
                        "background_notification_injected",
                        event,
                        queue_key=queue_key,
                        notification=notification_text[:200],
                    )

                # 目标聊天流收到过跨聊天投递：自动把 cross_chat 工具加进本轮工具表，
                # 让 agent 能直接查来源聊天流，而不必先 skills__load_tools。
                if self._preactivate_cross_chat_tools(reply_toolset, queue, queue_key, event):
                    tools = reply_toolset.executor.definitions()

                # 沉默提醒:读完后台通知之后、发起模型调用之前判定。
                # 模型长时间只调用工具、对用户一条消息都不发时注入一条 user 提醒;
                # 提醒后刷新记录器(轮次归零、时间基准重置、阶梯阈值切到 repeat_rounds),
                # 于是之后可再次提醒;提醒次数上限 silent_nudge_max。
                nudge_reason = self._nudge_reason(
                    reply_sent=state.reply_sent,
                    rounds=nudge_rounds,
                    next_at=nudge_next_at,
                    emitted=nudge_emitted,
                    deadline=nudge_deadline,
                )
                if native_vision_active:
                    await self._agent_refresh_default_images(
                        vision_context=vision_context,
                        queue_copy=queue_copy,
                        queue_key=queue_key,
                        numbering=numbering,
                        default_image_loader=default_image_loader,
                        pipeline_key=pipeline_key,
                        silent_remaining=silent_remaining,
                    )
                # 上下文窗口阈值（模型提供的 context_window）：
                # 80% 自动总结 → 仍 >60% 丢弃 reasoning → 仍 >60% 完整总结。
                await self._apply_context_limit(
                    event,
                    messages,
                    queue=queue,
                    queue_key=queue_key,
                    queue_copy=queue_copy,
                    stage="agent_loop",
                    state=state,
                )

                # 回复前注入：RUNTIME_DATA → REMINDER（防重复 / 沉默提醒）→ TIME。
                # TIME 是 terminal 块，组合器保证它位于消息列表最后一条。
                #
                # 时间上下文（DSH time-context 语义）：首次模型调用必注入，之后按
                # time_context_refresh_seconds（默认 600 秒）节流；注入的是带绝对
                # 时刻 + 时区说明 + 经过时长的一条 durable user 消息，保留在历史里。
                time_dynamic = self._time_context_dynamic(state, step=iteration + 1)
                profile_dynamic = await self._user_context_diff_dynamic(
                    event, queue_key, state
                )
                rendered = self._inject_runtime_blocks(
                    messages,
                    dynamic={
                        "silent_nudge": bool(nudge_reason),
                        **time_dynamic,
                        **profile_dynamic,
                    },
                    state=injection_state,
                )
                if "current_time" in rendered:
                    self._mark_time_context_injected(state)
                if "silent_nudge" in rendered:
                    nudge_rounds = 0
                    nudge_deadline = monotonic_seconds() + nudge_seconds
                    nudge_next_at = nudge_repeat_rounds
                    nudge_emitted += 1
                    self._logger.info(
                        "长任务沉默提醒已注入",
                        event_id=event.event_id,
                        queue_key=queue_key,
                        iteration=iteration + 1,
                        emitted=nudge_emitted,
                        reason=nudge_reason,
                    )
                    self._record_debug(
                        "silent_nudge",
                        event,
                        queue_key=queue_key,
                        iteration=iteration + 1,
                        emitted=nudge_emitted,
                        reason=nudge_reason,
                    )
                request_messages = (
                    vision_context.request_messages(messages) if native_vision_active else list(messages)
                )

                self._record_flow_request(
                    event, queue_key, request_messages, iteration=iteration + 1
                )
                remaining = silent_remaining()
                if remaining is not None and remaining <= 0:
                    cancel_for_silence("before_model")
                    return
                # Agno 接管「模型调用 → 工具执行 → 回填 → 再调用」的循环；
                # 这里只负责把编排器准备好的入参交出去，并把结果写回编排器状态。
                (
                    agno_outcome,
                    native_vision_active,
                    agno_tool_names,
                    agno_response,
                ) = await self._run_agno_agent_turn(
                    event=event,
                    queue=queue,
                    queue_copy=queue_copy,
                    queue_key=queue_key,
                    iteration=iteration,
                    messages=messages,
                    request_messages=request_messages,
                    reply_toolset=reply_toolset,
                    vision_context=vision_context,
                    native_vision_active=native_vision_active,
                    state=state,
                    tool_name_by_call_id=tool_name_by_call_id,
                    tool_failure_streak=tool_failure_streak,
                    max_iterations=max_iterations,
                    remaining=remaining,
                    silent_remaining=silent_remaining,
                    reset_silent_deadline=reset_silent_deadline,
                    cancel_for_silence=cancel_for_silence,
                )
                # 记住本会话已按需加载的技能：管线重建时新 executor 能恢复同一份
                # 工具清单，模型可见的 tools 数组不抖动（前缀缓存友好）。
                try:
                    from .skill_activation_state import remember_skill_activation

                    remember_skill_activation(
                        queue_key, reply_toolset.executor.activated_skill_names()
                    )
                except Exception:  # noqa: BLE001 - 记忆失败不影响回复
                    pass
                if agno_outcome == "silenced":
                    return
                if agno_outcome == "cancelled":
                    break
                if agno_outcome == "vision_lost" and not agno_tool_names:
                    vision_fallback_bonus = True
                    tools = reply_toolset.executor.definitions()
                    continue
                agno_last_text = str(agno_response.get("content") or "").strip()
                if not agno_tool_names:
                    if state.reply_sent:
                        self._record_debug("unsent_prose_after_reply", event, queue_key=queue_key,
                                           iteration=iteration + 1, draft_preview=agno_last_text[:200])
                        break
                    # 本轮模型没有调用任何工具：正文是写给自己的判断/草稿，不能外发。
                    # 与旧循环一致 —— 先给一次「请用 send_reply / cancel」提醒，
                    # 提醒过之后只留审计并结束本轮，交回外层收尾（空轮次 / 取消）。
                    if not state.reply_sent and not agno_reminded:
                        if self._append_block(
                            messages,
                            "no_tool_call_reminder",
                            dynamic={"no_tool_call_reminder": True},
                        ):
                            agno_reminded = True
                            self._record_debug(
                                "no_tool_call_reminder",
                                event,
                                queue_key=queue_key,
                                iteration=iteration + 1,
                                draft_preview=agno_last_text[:200],
                            )
                            continue
                    # 审核是否仍未决，直接读工具返回的历史记录，不依赖隐式状态。
                    review_requested = any(
                        message.get("role") == "tool"
                        and '"review_required"' in str(message.get("content") or "")
                        for message in messages[-8:]
                    )
                    if agno_last_text or review_requested:
                        # 没有工具调用的正文是内部草稿，不能外发；留审计后结束。
                        self._handle_unsent_prose(
                            event,
                            agno_last_text,
                            agno_response,
                            queue_key=queue_key,
                            iteration=iteration + 1,
                        )
                    else:
                        self._handle_empty_turn(
                            event,
                            agno_response,
                            queue_key=queue_key,
                            iteration=iteration + 1,
                        )
                    break
                nudge_rounds += 1
                (
                    tools,
                    nudge_rounds,
                    nudge_deadline,
                    tool_turn_done,
                ) = await self._agent_after_tool_calls(
                    event=event,
                    messages=messages,
                    tools=tools,
                    reply_toolset=reply_toolset,
                    vision_context=vision_context,
                    image_parts=[],
                    vision_just_disabled=False,
                    state=state,
                    nudge_rounds=nudge_rounds,
                    nudge_deadline=nudge_deadline,
                    nudge_seconds=nudge_seconds,
                )
                if tool_turn_done:
                    break
                await self._agent_inject_new_entries(
                    event=event,
                    queue_key=queue_key,
                    queue=queue,
                    queue_copy=queue_copy,
                    numbering=numbering,
                    messages=messages,
                    is_group=is_group,
                    rendered_user_ids=rendered_user_ids,
                    state=state,
                )
            # 保存编号映射（每轮更新）
            event.message_number_map = numbering.mapping

            # CANCELLED 是终态；不得通过挂起恢复把它直接改回 GENERATING。
            if state.cancelled or event.state == ReplyState.CANCELLED:
                break

            # 未回复且非取消 → 异常，结束
            if not state.reply_sent and not state.cancelled:
                break
            # 管线寿命：不再按回复次数销毁。每次回复后都挂起等待新消息/通知，
            # 只有挂起静默超时（默认 4 小时）或显式取消/致命错误才结束管线。
            if is_group:
                if await self._agent_group_pipeline_tail(
                    event=event,
                    queue=queue,
                    queue_copy=queue_copy,
                    queue_key=queue_key,
                    messages=messages,
                    numbering=numbering,
                    rendered_user_ids=rendered_user_ids,
                    state=state,
                    is_group=is_group,
                    reset_silent_deadline=reset_silent_deadline,
                ):
                    continue
                break
            # 非私聊 → 结束（兜底）
            if not is_private:
                break
            if not await self._agent_private_pipeline_tail(
                event=event,
                queue_key=queue_key,
                queue=queue,
                queue_copy=queue_copy,
                numbering=numbering,
                messages=messages,
                state=state,
                native_vision_active=native_vision_active,
                vision_context=vision_context,
            ):
                break
        if event.state == ReplyState.GENERATING and not event.is_terminal:
            try:
                event.transition(ReplyState.COMPLETED)
            except RuntimeError:
                pass
