"""Agno 驱动的「一次模型 + 工具循环」（默认路径）。

这里只负责把编排器已经准备好的东西交给 Agno，再把 Agno 的结果回填到编排器状态上：

* 入参：本轮完整 ``messages``（system + 动态上下文 + 历史 + 提醒块）、本轮工具表；
* 交给 Agno：模型调用、tool_calls 解析、工具执行（经 :meth:`execute_reply_tool`）、
  结果回填、再调用模型——直到模型不再要工具或命中工具轮数上限；
* 留在编排器：提示词、动态上下文、挂起/新消息、静默提醒、权限、发送副作用、
  取消语义、计费与调试记录。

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

#: magpie 本地网关的默认地址前缀（``MAGPIE_BASE_URL`` 去掉 ``/v1``）。
#: 网关自己记账（含缓存命中与计费），NeoBot 再记一遍就是双份。
_MAGPIE_BASE_URL_PREFIX = "http://127.0.0.1:9983"
#: magpie 网关的供应商名 / 注册名（``provider=magpie``）
_MAGPIE_PROVIDER_NAME = "magpie"


def _provider_wrappers(provider: Any) -> list[Any]:
    """展开 provider 包装层（原生视觉回退包装器），内层才是真正发请求的 provider。"""
    chain: list[Any] = []
    current = provider
    for _ in range(4):
        if current is None or any(current is item for item in chain):
            break
        chain.append(current)
        inner = getattr(current, "_primary", None)
        if inner is None:
            break
        current = inner
    return chain


def is_magpie_provider(provider: Any) -> bool:
    """provider 是否指向 magpie 本地网关。

    命中即表示「计费与缓存都归网关」，NeoBot 不再自己记账。三条判据任一成立即可：

    1. ``base_url`` 以 ``http://127.0.0.1:9983`` 开头（网关默认地址）；
    2. ``registered_key`` 或 ``provider_name`` 等于 ``magpie``；
    3. ``platform`` 字段就是 ``magpie``。

    provider 可能是原生视觉回退包装器，所以逐个展开包装层判断——外层未必代理
    ``base_url``，但真正发请求的是内层实例。
    """
    for candidate in _provider_wrappers(provider):
        base_url = getattr(candidate, "base_url", None)
        if isinstance(base_url, str) and base_url.strip().casefold().startswith(_MAGPIE_BASE_URL_PREFIX):
            return True
        registered = getattr(candidate, "registered_key", None)
        if isinstance(registered, str) and registered.strip().casefold() == _MAGPIE_PROVIDER_NAME:
            return True
        for attribute in ("platform", "provider_name"):
            value = getattr(candidate, attribute, None)
            if isinstance(value, str) and value.strip().casefold() == _MAGPIE_PROVIDER_NAME:
                return True
    return False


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
        async def call_model(request: list[dict], tools: list[dict] | None) -> dict:
            before = await self._emit_runtime_event(
                "model.call.before", event, queue_key=queue_key, iteration=iteration + 1,
                messages=request, tools=tools, timeout_seconds=model_timeout,
            )
            outgoing = before.payload.get("messages", request)
            response = before.result if before.consumed and isinstance(before.result, dict) else (
                await self._provider.chat(outgoing, tools=before.payload.get("tools", tools) or None)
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

        async def observe(request: list[dict], response: dict) -> None:
            # 续聊估价使用编排器消息序列；不要混入 Agno 临时生成的消息。
            # 视觉职责只在本文件里：构建 vision_context + 切换 native_vision_active，
            # 请求里的图片不再做扫描式表情确认（确认归 emoji 工具自身）。
            if not magpie_provider:
                self._record_cache_request(request_messages, {**response, "role": "assistant"})
            await self._record_context(event, request, iteration=iteration + 1,
                                       stage="agent_model_call", response=response)

        try:
            result = await run_agno_turn(
                provider=self._provider,
                messages=request_messages,
                bridge=bridge,
                # 外层 for 循环本身就是「一次模型调用」的粒度；Agno 之后会接管
                # 工具轮。这里传 1 表示：本次 run 只跑这一轮模型调用 + 本轮工具，
                # 之后的轮次由外层循环推进（它要注入动态上下文与静默提醒）。
                max_tool_turns=1,
                model_timeout=model_timeout,
                cancel_requested=lambda: bool(state.cancelled),
                response_observer=observe,
                model_caller=call_model,
                # 稳定会话标识：后续 continue_run / 审批持久化的挂载点。
                session_id=f"neobot:{queue_key}",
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
        new_messages = collect_new_messages(result, request_messages)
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
            assistant["extensions"] = extensions
        # 图片在本批工具结果里，Agno 会在下一次模型调用前交给模型；
        # 因此到这里才允许后续 send_reply 使用这些编号。
        commit_reviews = getattr(reply_toolset.executor, "commit_emoji_reviews", None)
        if callable(commit_reviews):
            commit_reviews()
        messages.extend(new_messages)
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
