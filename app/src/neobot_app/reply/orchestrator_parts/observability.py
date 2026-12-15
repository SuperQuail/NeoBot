"""调试记录、上下文落盘与聊天流快照。"""
from __future__ import annotations

from neobot_contracts.ports.runtime_event import RuntimeEnvelope
from neobot_app.reply.event import ReplyEvent
from ._runtime import asyncio

class ObservabilityMixin:
    def _flow_key(self, event: ReplyEvent, queue_key: str) -> str:
        ref = event.conversation_ref
        kind = getattr(ref, "kind", "") if ref is not None else ""
        return f"{kind}:{queue_key}" if kind else ""
    @staticmethod
    def _flow_queue_key(event: ReplyEvent) -> str:
        """从事件推导队列键(common 模式的 _generate_reply 拿不到 queue_key)。"""
        ref = event.conversation_ref
        if ref is None:
            return ""
        return str(getattr(ref, "id", "") or "")
    def _flow_conversation(self, event: ReplyEvent, queue_key: str) -> tuple[str, str]:
        ref = event.conversation_ref
        kind = getattr(ref, "kind", "") if ref is not None else ""
        return str(kind or ""), str(queue_key or "")
    def _current_model_name(self) -> str:
        return str(getattr(self._provider, "model", "") or "")
    def _record_flow_prompt(self, event: ReplyEvent, queue_key: str, prompt: str) -> None:
        """登记本轮 system 提示词;未接入面板时零开销。"""
        registry = self._flow_registry
        if registry is None:
            return
        key = self._flow_key(event, queue_key)
        if not key:
            return
        kind, conv_id = self._flow_conversation(event, queue_key)
        try:
            registry.record_prompt(
                key,
                system_prompt=prompt,
                model=self._current_model_name(),
                conversation_kind=kind,
                conversation_id=conv_id,
            )
        except Exception as exc:
            self._logger.warning("面板提示词快照登记失败", chat_flow_id=key, error=str(exc), exc_info=True)

    def _record_flow_request(
        self,
        event: ReplyEvent,
        queue_key: str,
        messages: list[dict],
        *,
        iteration: int = 0,
    ) -> None:
        """登记最近一次模型请求的消息列表。"""
        registry = self._flow_registry
        if registry is None:
            return
        key = self._flow_key(event, queue_key)
        if not key:
            return
        try:
            registry.record_request(
                key,
                messages=messages,
                model=self._current_model_name(),
                iteration=iteration,
            )
        except Exception as exc:
            self._logger.warning("面板请求快照登记失败", chat_flow_id=key, error=str(exc), exc_info=True)

    def _set_flow_active(self, event: ReplyEvent, queue_key: str, active: bool) -> None:
        registry = self._flow_registry
        if registry is None:
            return
        key = self._flow_key(event, queue_key)
        if not key:
            return
        try:
            registry.set_active(key, active)
        except Exception as exc:
            self._logger.warning("面板活动状态登记失败", chat_flow_id=key, error=str(exc), exc_info=True)

    def _record_debug(self, stage: str, event: ReplyEvent, **extra: object) -> None:
        self._debug_helper.record(stage, event, **extra)
    async def _record_context(
        self,
        event: ReplyEvent,
        messages: list[dict],
        *,
        iteration: int,
        stage: str,
        response: dict | None = None,
    ) -> None:
        """记录一轮模型调用的完整上下文与输出(滚动保留最近 N 轮,默认 100)。

        用于事后分析 token 构成:每轮迭代/每次模型调用一份,
        内容为发送给模型的完整 messages(含 system prompt)、模型输出(response)
        以及数据包中的 usage/缓存命中率。

        记录器是**纯内存 + 逐份 diff** 的(features/spec(10)):不再落盘,图片 base64
        在写入侧换成 sha256 哈希,因此这仍然走线程池、不阻塞事件循环。
        """
        recorder = self._context_recorder
        if recorder is None:
            return
        try:
            total_chars = 0
            for message in messages:
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if content is not None:
                    total_chars += len(str(content))

            # 模型输出与 usage(与 usage tracker 同一来源:extensions.usage)
            output_text = ""
            usage: dict | None = None
            if isinstance(response, dict):
                output_content = response.get("content")
                if output_content is not None:
                    output_text = str(output_content)
                extensions = response.get("extensions")
                if isinstance(extensions, dict):
                    candidate = extensions.get("usage")
                    if isinstance(candidate, dict):
                        usage = candidate
            cache_hit_rate: float | None = None
            if usage is not None:
                hit = usage.get("cache_hit_tokens", 0) or 0
                miss = usage.get("cache_miss_tokens", 0) or 0
                total = hit + miss
                if total > 0:
                    cache_hit_rate = round(hit / total, 4)

            conv_ref = event.conversation_ref
            from datetime import datetime, timezone

            conv_kind = getattr(conv_ref, "kind", "") if conv_ref else ""
            conv_id = getattr(conv_ref, "id", "") if conv_ref else ""
            # pipeline_key 让面板能把「提示词历史」按聊天流过滤（spec(3) §4.2）
            payload = {
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "stage": stage,
                "event_id": event.event_id,
                "mode": event.mode,
                "conversation_kind": conv_kind,
                "conversation_id": conv_id,
                "pipeline_key": f"{conv_kind}:{conv_id}" if conv_kind else "",
                "iteration": iteration,
                "messages_count": len(messages),
                "total_chars": total_chars,
                "estimated_tokens": self._estimate_tokens(messages),
                "output_chars": len(output_text),
                "output_estimated_tokens": int(len(output_text) / 0.75),
                "usage": usage,
                "cache_hit_tokens": (
                    usage.get("cache_hit_tokens", 0) if usage else None
                ),
                "cache_miss_tokens": (
                    usage.get("cache_miss_tokens", 0) if usage else None
                ),
                "cache_hit_rate": cache_hit_rate,
                "messages": messages,
                "response": response,
            }
            await asyncio.to_thread(recorder.record_context, payload)
        except Exception as exc:
            self._logger.debug(
                "聊天上下文记录失败",
                event_id=event.event_id,
                error=str(exc),
            )
    async def _emit_runtime_event(
        self, stage: str, event: ReplyEvent, **payload: object
    ) -> RuntimeEnvelope:
        return await self._debug_helper.emit_runtime_event(stage, event, **payload)
    async def _handle_runtime_failure(self, event: ReplyEvent, exc: Exception) -> None:
        return await self._debug_helper.handle_runtime_failure(
            event,
            exc,
            provider_error_message=self._provider_error_message,
            send_with_timeout=self._send_with_timeout,
        )
