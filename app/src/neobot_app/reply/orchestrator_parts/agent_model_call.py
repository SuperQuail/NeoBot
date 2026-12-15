"""agent 循环的模型调用与调用前后处理。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from neobot_app.reply.event import ReplyState
from neobot_app.reply.vision_context import ReplyVisionContext
from ._runtime import asyncio

if TYPE_CHECKING:
    from neobot_app.message.queue import MessageQueue
    from neobot_app.reply.event import ReplyEvent


class AgentModelCallMixin:

    async def _agent_pre_model_check(
        self,
        *,
        iteration: int,
        event: ReplyEvent,
        queue_key: str,
        messages: list[dict],
        native_vision_active: bool,
        tools: list[dict],
        reply_toolset: Any,
    ) -> tuple[bool, bool, list[dict]]:
        """模型调用前的待机/视觉能力检查；返回 (是否继续, 原生视觉开关, 工具定义)。"""
        # 待机熔断：进入待机后已启动的管线必须立刻停火，
        # 否则一次风暴期间仍然会把排队中的模型调用全部跑完。
        if self.is_standby():
            self._logger.warning(
                "Bot 已进入待机，回复管线提前结束",
                event_id=event.event_id,
                queue_key=queue_key,
                iteration=iteration + 1,
            )
            try:
                event.transition(ReplyState.CANCELLED)
            except RuntimeError:
                pass
            return False, native_vision_active, tools
        if self._provider is None:
            raise RuntimeError("未配置 chat provider，无法生成回复")

        current_vision = getattr(self._provider, "native_vision", False) is True
        if current_vision != native_vision_active:
            native_vision_active = current_vision
            tools = reply_toolset.executor.definitions()
            messages.append({"role": "user", "content": "[视觉能力变更] 原生视觉已关闭，图片未发送；外部图片解析工具已恢复，请按需重新解析。"})
        return True, native_vision_active, tools

    async def _agent_refresh_default_images(
        self,
        *,
        vision_context: ReplyVisionContext,
        queue_copy: MessageQueue,
        queue_key: str,
        numbering: Any,
        default_image_loader: Any,
        pipeline_key: str,
        silent_remaining: Callable[[], float | None],
    ) -> None:
        """刷新原生视觉的默认图片附件（超时只告警，不打断本轮）。"""
        try:
            await asyncio.wait_for(
                vision_context.refresh_defaults(
                    queue=queue_copy, queue_key=queue_key, numbering=numbering,
                    loader=default_image_loader, pipeline_key=pipeline_key,
                    threshold=self._get_native_vision_total_image_threshold(),
                ),
                timeout=max(0.1, silent_remaining() or self._get_dependency_timeout_seconds()),
            )
        except asyncio.TimeoutError:
            self._logger.warning("默认原生视觉图片加载超时", queue_key=queue_key)
