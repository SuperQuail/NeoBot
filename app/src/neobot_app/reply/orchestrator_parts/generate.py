"""模型回复生成与私聊历史压缩。"""

from __future__ import annotations

import json
from typing import Any
from neobot_app.prompt.assembly import assemble_initial_messages
from neobot_app.prompt.context import Scope
from neobot_app.reply.event import ReplyEvent, ReplyState
from neobot_app.reply.vision_context import append_image_context, labelled_tool_images, visible_content_length
from neobot_app.statistics.tracker import get_usage_tracker
from ._runtime import asyncio
from .prompt_blocks import tail_round_messages


class GenerateMixin:
    async def _compact_private_history(
        self,
        messages: list[dict],
        *,
        event: Any,
        queue_key: str,
    ) -> bool:
        """私聊超限时把较早历史压成 DSH 风格检查点；失败返回 False。

        这是**管线重建点**之一：压缩后 ``messages`` 的前缀被检查点替换，等价于
        重新开一段历史。消息编号不跟着重置——检查点正文里已经引用了旧编号，
        回退会撞号（见 prompt/session_numbering.py）。
        """
        from neobot_app.runtime.compact import compact_messages

        original = len(messages)
        max_tokens = self._get_private_chat_max_tokens()
        # 一次 compact 后仍可能超限（检查点本身较大）；最多再压两轮。
        for attempt in range(3):
            retain = 8 if attempt == 0 else max(2, 8 // (attempt + 1))
            try:
                result = await compact_messages(
                    self._provider,
                    messages,
                    retain=retain,
                    timeout=max(10.0, self._get_model_response_timeout_seconds(event)),
                )
            except Exception as exc:
                self._logger.warning(
                    "私聊上下文压缩失败",
                    event="reply.compact_failed",
                    chat_flow_id=f"private:{queue_key}",
                    event_id=event.event_id,
                    queue_key=queue_key,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return False
            if not result:
                self._logger.warning(
                    "私聊上下文压缩未产生有效检查点",
                    event="reply.compact_failed",
                    chat_flow_id=f"private:{queue_key}",
                    event_id=event.event_id,
                    queue_key=queue_key,
                    attempt=attempt + 1,
                )
                return False
            messages[:] = result["messages"]
            estimated = self._estimate_tokens(messages)
            self._logger.info(
                "私聊上下文已压缩",
                event="reply.compacted",
                chat_flow_id=f"private:{queue_key}",
                event_id=event.event_id,
                queue_key=queue_key,
                attempt=attempt + 1,
                removed_messages=result.get("removed", 0),
                messages_before=original,
                messages_after=len(messages),
                estimated_tokens=estimated,
                max_tokens=max_tokens,
            )
            self._record_debug(
                "private_context_compacted",
                event,
                queue_key=queue_key,
                attempt=attempt + 1,
                removed=result.get("removed", 0),
                before=original,
                after=len(messages),
                estimated_tokens=estimated,
                max_tokens=max_tokens,
            )
            if estimated < max_tokens:
                return True
        self._logger.warning(
            "私聊上下文压缩后仍超限",
            event="reply.compact_failed",
            chat_flow_id=f"private:{queue_key}",
            event_id=event.event_id,
            queue_key=queue_key,
            estimated_tokens=estimated,
            max_tokens=max_tokens,
        )
        return False

    @staticmethod
    def _estimate_tokens(messages: list[dict]) -> int:
        total_chars = sum(
            len(str({key: value for key, value in m.items() if key != "content"}))
            + visible_content_length(m.get("content"))
            for m in messages
        )
        # 中文为主：1 字符 ≈ 1.3-1.5 token；用 /0.75 做偏保守估计
        return int(total_chars / 0.75)

    def _history_queue_for_event(self, event: ReplyEvent) -> tuple[Any, str]:
        """common 模式的 (队列, 队列键)：agent 模式由调用方直接传，这里从事件反查。"""
        ref = event.conversation_ref
        if ref is None:
            return None, ""
        queue_key = str(getattr(ref, "id", "") or "")
        if not queue_key:
            return None, ""
        if str(getattr(ref, "kind", "") or "") == "group":
            return getattr(self, "_group_queue", None), queue_key
        return getattr(self, "_friend_queue", None), queue_key

    async def _generate_reply(
        self,
        event: ReplyEvent,
        prompt: str,
        role_messages: list[dict[str, str]] | None = None,
        context_messages: list[dict[str, str]] | None = None,
    ) -> str:
        event.transition(ReplyState.GENERATING)
        if self._provider is None:
            raise RuntimeError("未配置 chat provider，无法生成回复")

        # 历史总结（history compaction）：**普通模式的管线重建点**。
        # 每次 common 模式回复都是一条全新请求（等于重建管线），因此在这里判断是否
        # 触发了阈值/队列淘汰：触发就用主 provider 把最早的 60% 消息连同旧总结压成
        # 新总结，被覆盖的消息从渲染里摘掉、未覆盖的照常渲染，总结注入在聊天记录之前。
        history_summary: str | None = None
        history_queue, history_queue_key = self._history_queue_for_event(event)
        if history_queue is not None and history_queue_key:
            history_view, history_summary = await self._history_compaction_view(
                event, history_queue, history_queue_key
            )
            if history_view is not None:
                last_reply_message_id, all_new = self._resolve_last_reply(
                    history_queue, history_queue_key
                )
                role_messages = await self._build_role_messages(
                    event,
                    history_view,
                    history_queue_key,
                    last_reply_message_id=last_reply_message_id,
                    all_new=all_new,
                )

        # 尾部上下文：每轮会变的动态块（@ 提示 / 技能索引 / 允许工具）追加在
        # 聊天记录之后，绝不拼进 system —— 否则第 0 条一变，整条请求的前缀缓存归零。
        tail_context: list[dict[str, str]] = list(context_messages or ())
        tail_context.extend(
            tail_round_messages(
                self,
                scope=(
                    Scope.GROUP
                    if event.conversation_ref is not None
                    and event.conversation_ref.kind == "group"
                    else Scope.PRIVATE
                ),
                dynamic={"at_mention": self._is_at_mentioned_event(event)},
                features={
                    "agent_mode": False,
                    "official_platform": self._is_official_platform(event),
                },
            )
        )
        messages: list[dict] = assemble_initial_messages(
            system=prompt,
            history=role_messages,
            tail_context=tail_context,
            history_summary=history_summary,
        )
        common_image_parts: list[dict] = []
        if getattr(self._provider, "native_vision", False) is True:
            from neobot_app.skills.image_context_skill import ImageContextSkill

            loader = ImageContextSkill(adapter=self._adapter)
            loaded = await loader.load_message(
                event.message,
                max_images=self._get_native_vision_total_image_threshold(),
            )
            common_image_parts = labelled_tool_images(
                loaded,
                tool_call_id="当前消息默认图片",
                automatic=True,
                prompt_store=self._prompt_store,
            )
            if not json.loads(loaded).get("ok"):
                self._logger.warning("原生视觉图片加载失败", result=str(loaded))
                messages.append({"role": "user", "content": f"[图片未加载，不能声称看过图片] {loaded}"})
        if event.background_content:
            messages.append({"role": "user", "content": event.background_content})
            self._record_debug(
                "background_notification_injected_initial",
                event,
                notification=event.background_content[:200],
            )
        # 图片上下文是 RUNTIME_DATA：在提醒与时间块之前追加
        append_image_context(
            messages, common_image_parts, prompt_store=self._prompt_store
        )
        # 回复前注入：REMINDER（防重复）→ TIME（terminal，始终是最后一条消息）
        self._inject_runtime_blocks(messages, dynamic={"time_variant": "full"})
        self._record_flow_request(event, self._flow_queue_key(event), messages)
        timeout = self._get_model_response_timeout_seconds(event)
        before_model = await self._emit_runtime_event(
            "model.call.before", event, messages=messages, timeout_seconds=timeout
        )
        if before_model.consumed and isinstance(before_model.result, dict):
            response = before_model.result
        else:
            messages = before_model.payload.get("messages", messages)
            try:
                response = await asyncio.wait_for(
                    self._provider.chat(messages),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                event.error = f"AI response timed out after {timeout:.0f}s"
                # 交给回复收尾点统一记录，避免同一超时重复告警。
                raise
        after_model = await self._emit_runtime_event("model.call.after", event, messages=messages, response=response)
        response = after_model.payload.get("response", response)

        self._record_cache_request(messages, response)

        await self._record_context(
            event,
            messages,
            iteration=1,
            stage="common_model_call",
            response=response,
        )

        content = response.get("content", "")

        usage = (response.get("extensions") or {}).get("usage")
        if isinstance(usage, dict) and hasattr(self._provider, "model"):
            try:
                conv_ref = event.conversation_ref
                await get_usage_tracker().record(
                    module="reply_common",
                    model_name=self._provider.model,
                    registered_key=getattr(self._provider, "registered_key", ""),
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    cache_hit_tokens=usage.get("cache_hit_tokens", 0),
                    cache_miss_tokens=usage.get("cache_miss_tokens", 0),
                    conversation_kind=conv_ref.kind if conv_ref else "",
                    conversation_id=conv_ref.id if conv_ref else "",
                )
                if self._balance_checker is not None:
                    await self._balance_checker.check_and_notify()
            except Exception:
                pass

        text = content.strip() if isinstance(content, str) else str(content)
        event.generated_text = text
        self._record_debug("reply_generated", event, reply_text=text, response=response)
        return text
