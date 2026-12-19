"""Agno 驱动的「一次模型 + 工具循环」（默认路径）。

这里只负责把编排器已经准备好的东西交给 Agno，再把 Agno 的结果回填到编排器状态上：

* 入参：**本轮新增**的消息切片（新用户消息、静默提醒、图片附录…）与本轮 system 提示词；
* 交给 Agno：模型调用、tool_calls 解析、工具执行（经 :meth:`execute_reply_tool`）、
  结果回填、再调用模型——直到模型不再要工具或命中工具轮数上限；**对话历史由 Agno 的
  session 承载**（同一 ``neobot:<会话键>`` 的多次 run 共享一份历史）；
* 留在编排器：提示词、动态上下文、挂起/新消息、静默提醒、权限、发送副作用、
  取消语义、计费与调试记录。

编排器自己的 ``messages`` 列表仍然是 NeoBot 侧的完整 transcript（队列渲染 + 注入块 +
Agno 产出），用来做 token 估算、压缩、审核判定与观测；但它**不再整段喂给 Agno**——
每轮只发水位线之后的那几条，避免同一段历史在 NeoBot 与 session 里各存一份。

循环在调完一次模型、执行完一批工具后**交还**给外层 ``_run_agent_mode_inner``：
外层继续做增量注入（``wait`` 新消息、后台通知、挂起恢复、新成员档案）与视觉降级判断，
所以「多轮工具调用 + 动态上下文」两个语义都不会丢。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from neobot_app.reply.event import ReplyState
from .agent_state import AgentLoopState
from .empty_turn import _extract_finish_reason, _extract_usage_summary

if TYPE_CHECKING:
    from neobot_app.message.queue import MessageQueue
    from neobot_app.reply.event import ReplyEvent

#: ``AgentLoopState`` 上记录「已经喂到第几条」的属性名。
#:
#: 每条管线一份（``state`` 每次激活新建）：管线内 ``messages`` 只增不改，水位线之后就是
#: 本轮要发的新增部分；管线之间靠 Agno session 自己带着历史走，不靠这个数。
_SENT_THROUGH_ATTR = "agno_sent_through"


def split_system_prompt(messages: list[dict]) -> tuple[str | None, int]:
    """取出开头的 system 提示词并返回 ``(文本, 跳过的条数)``。

    提示词每轮都在变（技能索引、允许工具、群档案…），不能当成会话历史的一部分落进
    session：它作为 Agent 的 ``system_message``（``add_to_agent_memory=False``）每轮下发。
    """
    from neobot_app.reply.agno_adapter.model import content_to_text

    index = 0
    parts: list[str] = []
    while index < len(messages) and str(messages[index].get("role") or "") == "system":
        parts.append(content_to_text(messages[index].get("content")))
        index += 1
    if index == 0:
        return None, 0
    return "\n\n".join(part for part in parts if part), index


def _turn_delta(
    messages: list[dict], skip: int, *, sent_through: int | None
) -> tuple[list[dict], bool]:
    """算出本轮要发给 Agno 的那一段，以及要不要推进水位线。

    ``sent_through`` 是本管线内已经喂到第几条的位置（``None`` 表示没有会话历史，
    退回「每轮全量注入」的旧行为）。返回的第二项为真时，本轮结束后把水位线推到
    ``messages`` 的末尾——本轮发过的与 Agno 刚产出的都已经在 session 里了。
    """
    if sent_through is None:
        return list(messages[skip:]), False
    delta = list(messages[max(skip, sent_through):])
    if not delta:
        # 极端兜底：没有任何新增可发时，至少把最后一条消息重发一次，
        # 不让 Agno 收到空输入（按设计每轮都会注入时间块，正常走不到这里）。
        delta = list(messages[-1:])
    return delta, True

#: magpie 本地网关的判据统一由 :mod:`neobot_app.magpie.entry` 提供；
#: 命中即表示「计费与缓存都归网关」，NeoBot 不再自己记账。
def _is_invalid_request_error(exc: BaseException) -> bool:
    """上游 400 invalid_request / Duplicate call_id：请求体结构非法。

    这类失败通常意味着会话历史里已有重复的 ``tool_call_id``（或孤儿 tool 回执），
    换一个宽容的上游或许能过，但下一次还会再犯；把它识别出来是为了自动重置该会话。
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        response = getattr(current, "response", None)
        status = getattr(response, "status_code", None) or getattr(current, "status_code", None)
        if status == 400:
            return True
        text = str(current).casefold()
        if ("400" in text or "invalid_request" in text) and any(
            marker in text
            for marker in ("invalid request", "invalid_request", "bad request", "duplicate")
        ):
            return True
        current = (
            getattr(current, "original", None)
            or getattr(current, "__cause__", None)
            or getattr(current, "__context__", None)
        )
    return False


def is_magpie_provider(provider: Any) -> bool:
    """provider（含原生视觉回退包装层）是否指向 Magpie 本地网关。"""
    from neobot_app.magpie.entry import is_magpie_provider as _entry_is_magpie_provider

    return _entry_is_magpie_provider(provider)


class AgentAgnoTurnMixin:
    async def _run_agno_agent_turn(
        self,
        *,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        iteration: int,
        messages: list[dict],
        request_messages: list[dict],
        reply_toolset: Any,
        vision_context: Any,
        native_vision_active: bool,
        state: AgentLoopState,
        tool_name_by_call_id: dict[str, str],
        tool_failure_streak: dict[str, int],
        max_iterations: int,
        remaining: float | None,
        silent_remaining,
        reset_silent_deadline,
        cancel_for_silence,
    ) -> tuple[str, bool, list[str], dict]:
        """跑一次 Agno 工具循环并回填状态。

        返回 ``(outcome, native_vision_active)``，``outcome`` 取值：

        - ``"continue"``：正常结束，外层继续走「模型不再要工具」的收尾判定；
        - ``"silenced"``：静默预算耗尽，调用方直接返回；
        - ``"cancelled"``：工具主动取消，调用方按取消收尾。
        """
        from neobot_app.reply.agno_adapter import run_agno_turn
        from neobot_app.reply.agno_adapter.events import AgnoTurnTimeout
        from neobot_app.reply.agno_adapter.session import (
            get_session_store,
            session_id_for,
        )
        from neobot_app.reply.agno_adapter.turn import collect_new_messages

        batch_image_parts: list[dict] = []
        bridge = self._agno_tool_bridge(
            event=event,
            queue=queue,
            queue_copy=queue_copy,
            queue_key=queue_key,
            iteration=iteration,
            reply_toolset=reply_toolset,
            tool_name_by_call_id=tool_name_by_call_id,
            tool_failure_streak=tool_failure_streak,
            silent_remaining=silent_remaining,
            reset_silent_deadline=reset_silent_deadline,
            batch_image_parts=batch_image_parts,
        )
        # 工具执行期间也要重置静默截止：与旧循环「每条工具前 reset」一致，
        # 由 execute_reply_tool 内部调用同一个 reset_silent_deadline 完成。
        model_timeout = (
            max(0.1, remaining) if remaining is not None else self._get_model_response_timeout_seconds(event)
        )
        # ── 历史归属：Agno session 存历史，本轮只发新增 ──
        # system 提示词单独作为 Agent 的 system_message 每轮下发；其余历史由 session 回放，
        # 编排器的 messages 只用于构造提示词/动态上下文与本地观测。
        store = get_session_store()
        session_id = session_id_for(queue_key)
        system_prompt, skip = split_system_prompt(messages)
        sent_through = getattr(state, _SENT_THROUGH_ATTR, None)
        if sent_through is None and store.enabled:
            # 管线第一轮：会话里已经带过的部分不再重发（冷启动时等于全量注入一次，
            # 之后每次只发这个会话没见过的新增）。
            sent_through = skip + await store.known_prefix(session_id, messages[skip:])
            # 必须**在匹配之后**裁剪：先按裁剪前的会话算出水位线，再把会话裁到 70%。
            # 这样本轮不会因为裁剪丢掉刚匹配上的位置，之后几轮窗口纯追加、前缀稳定。
            try:
                await store.trim_history(session_id)
            except Exception:  # 裁剪失败不能阻塞回复（多花一点 token 而已）
                pass
        elif store.enabled:
            # 管线中途（挂起恢复 / 连续会话）：会话涨过回放上限后 Agno 的
            # ``get_messages(limit=N)`` 会重新每轮滑窗——按进程内计数提前裁掉，
            # 别等到下一次管线重建。计数未知时该方法自行 no-op。
            try:
                await store.maybe_trim_history(session_id)
            except Exception:  # 裁剪失败不能阻塞回复
                pass
        delta_messages, track_watermark = _turn_delta(messages, skip, sent_through=sent_through)
        # 原生视觉的图片附录拼在本轮增量末尾，因此历史仍然是纯文本。
        outgoing_messages = (
            vision_context.request_messages(delta_messages) if native_vision_active else delta_messages
        )

        async def call_model(request: list[dict], tools: list[dict] | None) -> dict:
            before = await self._emit_runtime_event(
                "model.call.before", event, queue_key=queue_key, iteration=iteration + 1,
                messages=request, tools=tools, timeout_seconds=model_timeout,
            )
            outgoing = before.payload.get("messages", request)
            if before.consumed and isinstance(before.result, dict):
                response = before.result
            else:
                from neobot_chat.magpie_callers import magpie_caller

                ref = getattr(event, "conversation_ref", None)
                caller = "group" if getattr(ref, "kind", "") == "group" else "private"
                with magpie_caller(caller):
                    response = await self._provider.chat(
                        outgoing, tools=before.payload.get("tools", tools) or None
                    )
            after = await self._emit_runtime_event(
                "model.call.after", event, queue_key=queue_key, iteration=iteration + 1,
                messages=outgoing, response=response,
            )
            # 保留真实下发的图片与消息，用于观测和表情确认。
            request[:] = outgoing
            return after.payload.get("response", response)

        # magpie 网关自己记账（含缓存命中），NeoBot 从这里起不再重复记录。
        magpie_provider = is_magpie_provider(self._provider)

        # ── 本轮开始前的队列条目身份 ──
        # 本轮的工具调用 / 自身发言在工具执行期间就入队了，而模型思考要等本 run 结束
        # 才拿到（Agno 把 ``reasoning_content`` 放在 assistant 消息上）。这里记下
        # 「跑之前队列里已经有什么」，跑完据此把思考回填到**本轮新增**的条目上
        # （见 ``_attach_turn_reasoning``）。
        queue_reasoning_before = self._reasoning_identity_snapshot(
            queue, queue_copy, queue_key
        )

        async def observe(request: list[dict], response: dict) -> None:
            # 视觉职责只在本文件里：构建 vision_context + 切换 native_vision_active，
            # 请求里的图片不再做扫描式表情确认（确认归 emoji 工具自身）。
            await self._record_context(event, request, iteration=iteration + 1,
                                       stage="agent_model_call", response=response)

        try:
            result = await run_agno_turn(
                provider=self._provider,
                # 只发本轮新增；历史由 session 回放（见 session.py）
                messages=outgoing_messages,
                system_prompt=system_prompt,
                bridge=bridge,
                # 外层 for 循环本身就是「一次模型调用」的粒度；Agno 之后会接管
                # 工具轮。这里传 1 表示：本次 run 只跑这一轮模型调用 + 本轮工具，
                # 之后的轮次由外层循环推进（它要注入动态上下文与静默提醒）。
                max_tool_turns=1,
                model_timeout=model_timeout,
                cancel_requested=lambda: bool(state.cancelled),
                response_observer=observe,
                model_caller=call_model,
                # 稳定会话键（不是事件 id）：同一聊天的多次 run 共享一份会话历史，
                # 进程重启后也接着上一段对话；store 给出 db 时历史归 Agno。
                session_id=session_id,
                session_store=store,
            )
        except AgnoTurnTimeout:
            if remaining is not None:
                cancel_for_silence("model")
                return "silenced", native_vision_active, [], {}
            event.error = "AI response timed out"
            try:
                event.transition(ReplyState.CANCELLED)
            except RuntimeError:
                pass
            self._logger.warning(
                "agent 模式模型调用超时",
                event_id=event.event_id,
                queue_key=queue_key,
                timeout_seconds=self._get_model_response_timeout_seconds(event),
            )
            return "silenced", native_vision_active, [], {}
        except Exception as exc:
            # 上游判 400 invalid_request：会话历史大概率已经脏了（重复 tool_call_id /
            # 孤儿 tool 回执）。不清理的话下一轮还会带着同一份脏历史重跑，失败还会
            # 继续把历史写长，自我强化。这里清掉该会话并重置水位线，下一轮从干净
            # 上下文重建；当前这次异常照常上抛，由外层按失败收尾。
            if store.enabled and _is_invalid_request_error(exc):
                cleared = False
                try:
                    cleared = await store.clear_session(session_id)
                except Exception:  # noqa: BLE001 - 清理失败不遮蔽原始异常
                    cleared = False
                setattr(state, _SENT_THROUGH_ATTR, None)
                self._logger.warning(
                    "上游判定请求体非法，已重置会话历史以便下一轮恢复",
                    event="agent.session.invalid_request_reset",
                    event_id=event.event_id,
                    queue_key=queue_key,
                    session_id=session_id,
                    cleared=cleared,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            raise
        reset_silent_deadline()

        # ── 调试 / 计费：与内建循环写入同一批记录 ──
        usage = result.usage
        if isinstance(usage, dict) and hasattr(self._provider, "model") and not magpie_provider:
            try:
                from neobot_app.statistics.tracker import get_usage_tracker

                conv_ref = event.conversation_ref
                await get_usage_tracker().record(
                    module="reply_agent",
                    model_name=self._provider.model,
                    registered_key=getattr(self._provider, "registered_key", ""),
                    input_tokens=usage.get("input_tokens", 0),
                    output_tokens=usage.get("output_tokens", 0),
                    cache_hit_tokens=usage.get("cache_hit_tokens", 0),
                    cache_miss_tokens=usage.get("cache_miss_tokens", 0),
                    conversation_kind=conv_ref.kind if conv_ref else "",
                    conversation_id=conv_ref.id if conv_ref else "",
                )
                if self._balance_checker is not None:
                    await self._balance_checker.check_and_notify()
            except Exception:
                pass
        if usage is not None:
            fake_response = result.raw_response
            counters = _extract_usage_summary(fake_response)
            self._record_debug(
                "agent_iteration",
                event,
                queue_key=queue_key,
                iteration=iteration + 1,
                response=fake_response,
                finish_reason=_extract_finish_reason(fake_response) or None,
                max_tokens=getattr(self._provider, "max_tokens", None),
                output_tokens=counters["output_tokens"],
                reasoning_tokens=counters["reasoning_tokens"],
                engine="agno",
                model_calls=result.model_calls,
                tools=result.tool_names,
                **({"billing": "magpie"} if magpie_provider else {}),
            )

        # ── 把 Agno 新增的消息接回编排器消息列表 ──
        # 判据是 run_output.messages 自己的标记（历史 / 本轮输入 / 本轮产出），
        # 不再按内容反推「消费了多少历史」。
        new_messages = collect_new_messages(result)
        # 不重放未被 Agno 执行的工具；未知/禁用工具只产生拒绝回执。
        for message in new_messages:
            if message.get("role") == "tool" and message.get("content") == (
                "Error: The requested tool does not exist or is not available."
            ):
                name = message.get("name", "")
                executor = reply_toolset.executor
                if name and not executor.is_tool_authorized(name):
                    message["content"] = executor.authorization_error(name)
        # 上游协议可能依赖上一条 assistant 消息的推理数据和签名。
        assistant = next((item for item in new_messages if item.get("role") == "assistant"), None)
        extensions = result.raw_response.get("extensions")
        if assistant is not None and isinstance(extensions, dict):
            # 合并而不是覆盖：``_agno_result_to_dict`` 已经从 Agno 消息带回了思考
            # （extensions.reasoning），整段替换会把它冲掉。
            existing = assistant.get("extensions")
            assistant["extensions"] = (
                {**existing, **extensions} if isinstance(existing, dict) else extensions
            )
        # 图片在本批工具结果里，Agno 会在下一次模型调用前交给模型；
        # 因此到这里才允许后续 send_reply 使用这些编号。
        commit_reviews = getattr(reply_toolset.executor, "commit_emoji_reviews", None)
        if callable(commit_reviews):
            commit_reviews()
        # ── 本轮 assistant 的思考落进会话历史 ──
        # 思考跟着本轮新入队的工具调用 / 自身发言一起进队列，管线重建后
        # role_messages 能把它还原成 ``extensions.reasoning``，4 小时静默压缩的
        # transcript 也能读到它（见 message/queue_parts/text.py 的 verbose 渲染）。
        self._attach_turn_reasoning(
            queue,
            queue_copy,
            queue_key,
            reasoning=self._turn_reasoning(new_messages, result),
            known_identities=queue_reasoning_before,
        )
        messages.extend(new_messages)
        # 水位线推进到「本轮发过的 + Agno 刚产出的」末尾：这些都已经在 session 里，
        # 下一轮只发之后新增的部分（提醒块、新消息、图片附录…）。
        setattr(state, _SENT_THROUGH_ATTR, len(messages) if track_watermark else None)
        if batch_image_parts or result.image_parts:
            vision_context.manual_parts.extend(batch_image_parts)
            vision_context.manual_parts.extend(result.image_parts)

        # 原生视觉在工具执行中被关掉 → 与内建循环一致地恢复解析工具并重试
        vision_lost = native_vision_active and getattr(self._provider, "native_vision", False) is not True
        if vision_lost:
            native_vision_active = False
            self._append_block(messages, "vision_fallback_notice", dynamic={"vision_fallback": True})
            self._record_debug(
                "native_vision_fallback",
                event,
                queue_key=queue_key,
                degradation=getattr(self._provider, "vision_degradation", None),
            )

        # 技能按需加载 / 跨聊天预激活后的工具表由下一轮 definitions() 重新取；
        # 这里只记录，避免外层拿过期定义做判断。
        if result.tool_names:
            self._logger.debug(
                "Agno 工具循环结束",
                event_id=event.event_id,
                queue_key=queue_key,
                iteration=iteration + 1,
                tools=result.tool_names,
                model_calls=result.model_calls,
                failures=result.tool_failures,
            )
        calls = result.raw_response.get("tool_calls") or []
        names = [str((call.get("function") or {}).get("name") or "") for call in calls if isinstance(call, dict)]
        if state.cancelled or event.state == ReplyState.CANCELLED:
            return "cancelled", native_vision_active, names, result.raw_response
        return "vision_lost" if vision_lost else "continue", native_vision_active, names, result.raw_response

    # ── 模型思考（reason content）进历史 ────────────────────────────

    @staticmethod
    def _reasoning_identity_snapshot(
        queue: MessageQueue, queue_copy: MessageQueue, queue_key: str
    ) -> set[str]:
        """本轮开始前两个队列的条目身份快照（去重成一份）。

        认不出的队列（测试替身）视为空快照：不认识的条目一个都不改。
        """
        known: set[str] = set()
        for candidate in (queue, queue_copy):
            entries = getattr(candidate, "entry_identities", None)
            if not callable(entries):
                continue
            try:
                known.update(entries(queue_key) or ())
            except Exception:  # 替身队列读不出身份：当作没有快照
                continue
        return known

    @staticmethod
    def _turn_reasoning(new_messages: list[dict], result: Any) -> str:
        """本轮新产出消息里的思考文本（reason content），没有就返回空串。

        取 ``extensions`` 的中立载体（``extensions["reasoning"]``）或 provider 自己的
        命名空间（DeepSeek 的 ``reasoning_content`` / Anthropic 的 ``thinking``）——
        统一走 ``neobot_chat.reasoning_replay.extract_reasoning``，不在这里另立一套键名。
        先看本轮新产出的 assistant 消息，缺失时回退到原始响应。
        """
        from neobot_chat.reasoning_replay import extract_reasoning

        def first(messages: list[dict]) -> str:
            for message in messages:
                if str(message.get("role") or "") != "assistant":
                    continue
                text, _redacted = extract_reasoning(message.get("extensions"))
                if text:
                    return str(text)
            return ""

        found = first(list(new_messages or ()))
        if found:
            return found
        response = getattr(result, "raw_response", None)
        if isinstance(response, dict) and isinstance(response.get("extensions"), dict):
            text, _redacted = extract_reasoning(response.get("extensions"))
            if text:
                return str(text)
        return ""

    def _attach_turn_reasoning(
        self,
        queue: Any,
        queue_copy: Any,
        queue_key: str,
        *,
        reasoning: str,
        known_identities: set[str] | None = None,
    ) -> int:
        """把本轮思考写进本轮新入队的工具调用 / 自身发言条目（返回附着条数）。

        思考只在**进程内队列**里：与历史总结一样不落盘（重启即丢），但管线因寿命
        耗尽 / 挂起恢复 / 静默销毁而重建时仍在——角色消息重建与压缩 transcript 都
        读得到。写失败只记日志：思考丢了不该影响回复本身。
        """
        text = str(reasoning or "").strip()
        if not text:
            return 0
        attached = 0
        for candidate in (queue, queue_copy):
            attach = getattr(candidate, "attach_turn_reasoning", None)
            if not callable(attach):
                continue
            try:
                attached += int(
                    attach(queue_key, text, known_identities=known_identities or ())
                    or 0
                )
            except Exception as exc:  # 兜底：思考入历史失败不影响回复
                logger = getattr(self, "_logger", None)
                if logger is not None:
                    logger.warning(
                        "模型思考未写入会话上下文",
                        queue_key=queue_key,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
        return attached
