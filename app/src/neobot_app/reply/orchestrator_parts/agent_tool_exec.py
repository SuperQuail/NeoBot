"""agent 工具调用的执行、超时处理与结果回填。

**唯一执行入口是 :meth:`AgentToolExecMixin.execute_reply_tool`。** 所有调用方
（``agent_loop.py`` 的 Agno 轮次、``agent_agno_turn.py``，以及它们的
``AgnoToolBridge``）最终都只经过它：权限判定、运行期钩子、超时/``wait`` 额度、
脱敏、失败软提示、图片附件与 compact 历史写入都在这一个方法里，不存在第二条
"事后补执行 tool_call" 的路径。新增工具执行逻辑请改这里，不要再复制一套循环。
"""

from __future__ import annotations

from neobot_contracts.ports.speaking import SpeechBlocked

from typing import TYPE_CHECKING, Any

from neobot_app.bot_accounts import bot_account_for_event
from neobot_app.message.history_recorder import CURRENT_SENT_ACTION_SCOPE, SentActionScope
from neobot_app.message.queue import SelfSentToolCall
from neobot_app.reply.tool_parts.common import self_records_send_history
from neobot_app.reply.vision_context import labelled_tool_images
from .tool_text import (
    _MAX_TOOL_LOG_CHARS,
    _TOOL_FAILURE_HINT_AFTER,
    _bounded_tool_text,
    _parse_tool_args,
    _redacted_error_text,
    _redacted_tool_text,
    _safe_tool_args,
    _scrub_secret_values,
)

if TYPE_CHECKING:
    from neobot_app.message.queue import MessageQueue
    from neobot_app.reply.event import ReplyEvent


def _tool_call_ok(result: object, error: str | None) -> bool:
    """工具调用是否成功；只用于 compact 历史里的成功/失败标记。"""
    if error is not None:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, dict):
        if result.get("ok") is False:
            return False
        status = str(result.get("status") or "").strip().casefold()
        if status in {"failed", "error"}:
            return False
        return True
    text = str(result or "").strip()
    if not text:
        return True
    if text.startswith("错误") or text.startswith("失败"):
        return False
    lowered = text.casefold()
    return not (lowered.startswith("error:") or lowered.startswith("error ") or lowered.startswith("failed"))


class AgentToolExecMixin:
    async def execute_reply_tool(
        self,
        name: str,
        args: dict,
        *,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        iteration: int,
        tool_call_id: str,
        reply_toolset: Any,
        tool_name_by_call_id: dict[str, str],
        tool_failure_streak: dict[str, int],
        silent_remaining,
        reset_silent_deadline,
    ) -> tuple[object | None, str | None, str | None, list[dict]]:
        """执行单条工具调用——本模块**唯一**的执行入口。

        权限判定、运行期钩子（tool.call.before/after）、超时、脱敏、失败软提示、
        图片附件与 compact 历史写入都在这里，只执行一次——不存在"Agno 执行完再被
        编排器补执行一遍"的路径。

        返回 ``(result, tool_error, safe_result, image_parts)``。
        """
        image_parts: list[dict] = []
        safe_args = _safe_tool_args(args)
        self._logger.debug(
            "开始执行工具",
            event="tool.started",
            chat_flow_id=(f"{event.conversation_ref.kind}:{queue_key}" if event.conversation_ref else queue_key),
            event_id=event.event_id,
            tool=name,
            args=safe_args,
        )
        self._record_debug(
            "tool_called",
            event,
            queue_key=queue_key,
            iteration=iteration + 1,
            tool_name=name,
            tool_args=safe_args,
        )
        wait_extra_seconds = 0.0
        if name == "wait":
            raw_seconds = args.get("seconds", 20)
            try:
                parsed_seconds = int(raw_seconds)
            except (ValueError, TypeError):
                parsed_seconds = 20
            wait_extra_seconds = float(max(1, min(parsed_seconds, self._get_max_wait_seconds())))
        reset_silent_deadline(wait_extra_seconds)
        result: object | None = None
        raw_result: object | None = None
        safe_result: str | None = None
        tool_error: str | None = None
        tool_failure_key = self._tool_failure_key(name, args)
        # 本次工具调用的上下文：真实 call_id（写进 self-sent 记录，重建历史里的
        # tool_call_id 才能与 Agno session 一致）+ 外发记录器（源队列 + 管线快照）。
        # 发送类 handler 拿到 call_id 后写回带真实参数的记录；其余外发动作
        # （onebot__call / 技能直发 / 戳一戳 / 群管理…）走同一个记录入口，
        # 因此「bot 看得到自己发过什么」不再依赖任何工具名白名单。
        self._bind_executor_call_id(reply_toolset, tool_call_id)
        scope = SentActionScope(
            recorder=self._sent_action_recorder(
                event=event, queue=queue, queue_copy=queue_copy, queue_key=queue_key
            ),
            call_id=str(tool_call_id or ""),
            conversation=event.conversation_ref,
        )
        scope_token = CURRENT_SENT_ACTION_SCOPE.set(scope)
        try:
            if not reply_toolset.executor.is_tool_authorized(name):
                result = reply_toolset.executor.authorization_error(name)
            else:
                before_tool = await self._emit_runtime_event(
                    "tool.call.before",
                    event,
                    queue_key=queue_key,
                    iteration=iteration + 1,
                    tool_name=name,
                    # 保持可变原始参数供 before 钩子注入/改写工具调用
                    tool_args=args,
                )
                name = str(before_tool.payload.get("tool_name", name))
                args = _parse_tool_args(before_tool.payload.get("tool_args", args))
                safe_args = _safe_tool_args(args)

                # A hook may rewrite both tool and arguments. Recompute
                # wait allowance and authorization from the final call.
                wait_extra_seconds = 0.0
                if name == "wait":
                    raw_seconds = args.get("seconds", 20)
                    try:
                        parsed_seconds = int(raw_seconds)
                    except (ValueError, TypeError):
                        parsed_seconds = 20
                    wait_extra_seconds = float(
                        max(
                            1,
                            min(
                                parsed_seconds,
                                self._get_max_wait_seconds(),
                            ),
                        )
                    )
                reset_silent_deadline(wait_extra_seconds)
                tool_failure_key = self._tool_failure_key(name, args)
                if not reply_toolset.executor.is_tool_authorized(name):
                    result = reply_toolset.executor.authorization_error(name)
                elif before_tool.consumed:
                    result = before_tool.result
                else:
                    # 工具不设超时：耗时取决于依赖（模型/图片下载/进程）而不可预知，
                    # 掐断会把可恢复的等待变成失败。模型调用超时仍在适配层保留。
                    result = await reply_toolset.executor.execute(name, args)
            after_tool = await self._emit_runtime_event(
                "tool.call.after",
                event,
                queue_key=queue_key,
                iteration=iteration + 1,
                tool_name=name,
                # after 事件不再携带原始参数，使用脱敏后的参数文本
                tool_args=safe_args,
                tool_result=result,
            )
            result = after_tool.payload.get("tool_result", result)
            if getattr(self._provider, "native_vision", False) is True:
                from neobot_app.skills.image_context_skill import ImageContextResult

                if isinstance(result, ImageContextResult):
                    image_parts.extend(
                        labelled_tool_images(
                            result,
                            tool_call_id=tool_call_id,
                            prompt_store=getattr(self, "_prompt_store", None),
                        )
                    )
                    note_images = getattr(
                        reply_toolset.executor, "note_emoji_images_added", None
                    )
                    if callable(note_images):
                        note_images(result)
            raw_result = result
            safe_result = _redacted_tool_text(result, _MAX_TOOL_LOG_CHARS)
            result = _bounded_tool_text(result)
        except SpeechBlocked:
            raise
        except Exception as tool_exc:
            # 保留失败原因：只记 error_type 的话，日志与模型都拿不到
            # 真实原因（旧实现连 str(exc) 都没保留）。回给模型的文案
            # 先脱敏，避免异常信息里的密钥进入 LLM 上下文。
            raw_detail = f"{type(tool_exc).__name__}: {tool_exc}".strip()
            detail = _scrub_secret_values(raw_detail)[:300]
            tool_error = f"工具 {name} 执行失败：{detail}"
            self._logger.warning(
                "工具执行失败",
                event="tool.failed",
                chat_flow_id=(
                    f"{event.conversation_ref.kind}:{queue_key}" if event.conversation_ref else queue_key
                ),
                event_id=event.event_id,
                tool=name,
                error=detail,
            )
            await self._emit_runtime_event(
                "tool.call.after",
                event,
                queue_key=queue_key,
                iteration=iteration + 1,
                tool_name=name,
                tool_args=safe_args,
                tool_error=tool_error,
            )
        finally:
            CURRENT_SENT_ACTION_SCOPE.reset(scope_token)
        if tool_call_id:
            tool_name_by_call_id[tool_call_id] = name
        if tool_error is not None:
            tool_failure_streak[tool_failure_key] = tool_failure_streak.get(tool_failure_key, 0) + 1
            failures = tool_failure_streak[tool_failure_key]
            if failures >= _TOOL_FAILURE_HINT_AFTER:
                # 软限制：只提示不短路。同工具同参数连续失败说明大概率是
                # 环境/权限问题，再重试只会把推理链拖长（截断的放大器）；
                # 但调用依旧真实执行，修复环境后立刻就能继续用。
                self._logger.warning(
                    f"工具连续失败，已附加软提示: {name}",
                    event_id=event.event_id,
                    tool=name,
                    failures=failures,
                )
                self._record_debug(
                    "tool_repeat_failure_hint",
                    event,
                    queue_key=queue_key,
                    iteration=iteration + 1,
                    tool_name=name,
                    tool_args=safe_args,
                    failures=failures,
                    tool_error=tool_error,
                )
            self._record_debug(
                "tool_failed",
                event,
                queue_key=queue_key,
                iteration=iteration + 1,
                tool_name=name,
                tool_args=safe_args,
                tool_error=tool_error,
            )
        else:
            tool_failure_streak.pop(tool_failure_key, None)
            self._logger.debug(
                "工具执行完成",
                event="tool.completed",
                chat_flow_id=(
                    f"{event.conversation_ref.kind}:{queue_key}" if event.conversation_ref else queue_key
                ),
                event_id=event.event_id,
                tool=name,
                result_chars=len(str(safe_result)),
            )
            self._record_debug(
                "tool_returned",
                event,
                queue_key=queue_key,
                iteration=iteration + 1,
                tool_name=name,
                tool_args=safe_args,
                tool_result=safe_result,
            )
        # 非发送工具也留痕：低权重入队（重置后 compact 重建）+ 异步落库。
        # 发送/外发类工具在本次调用里已经自己写过 full self-sent 记录
        # （`scope.recorded`），再补一条 compact 只会重复且丢掉正文。
        call_ok = _tool_call_ok(raw_result if raw_result is not None else result, tool_error)
        sent_recorded = scope.recorded > 0
        # 声明式发送工具（send_reply / speak / send_long_reply / send_official_markdown）
        # 成功时自带 full 记录；失败时没有正文记录，补一条 compact 失败历史，
        # 避免重置后模型以为「从没试过」。
        if not sent_recorded and (not self_records_send_history(name) or not call_ok):
            self._record_tool_call_history(
                event=event,
                queue=queue,
                queue_copy=queue_copy,
                queue_key=queue_key,
                name=name,
                arguments=args if isinstance(args, dict) else {},
                result=result,
                ok=call_ok,
                error=tool_error,
                call_id=tool_call_id,
                compact=True,
            )
        return result, tool_error, safe_result, image_parts

    @staticmethod
    def _bind_executor_call_id(reply_toolset: Any, tool_call_id: str) -> None:
        """把当前 call_id 交给工具执行器：发送类 handler 才能把它写进历史。"""
        setter = getattr(getattr(reply_toolset, "executor", None), "set_current_tool_call_id", None)
        if callable(setter):
            setter(str(tool_call_id or ""))

    def _sent_action_recorder(
        self,
        *,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
    ) -> Any:
        """本次工具调用的外发记录器（源队列 + 管线快照，与 send_reply 同一条通道）。

        `record_sent_action` 会优先用它：技能/动作类工具（onebot__call、
        image_send、群管理…）因此获得与 `send_reply` 完全相同的自见性。
        """
        factory = getattr(getattr(self, "_sender", None), "action_recorder", None)
        if not callable(factory):
            return None
        try:
            sink = self._self_sent_sink(queue, queue_copy, queue_key)
            return factory(sink, bot_account=bot_account_for_event(event, self._config))
        except Exception:
            return None

    def _agno_tool_bridge(
        self,
        *,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        iteration: int,
        reply_toolset: Any,
        tool_name_by_call_id: dict[str, str],
        tool_failure_streak: dict[str, int],
        silent_remaining,
        reset_silent_deadline,
        batch_image_parts: list[dict],
    ) -> Any:
        """把单条工具执行包装成 Agno 能调用的桥。

        Agno 只负责「决定调哪个工具、传什么参数、把结果回填给模型」；真正的执行
        仍然走 :meth:`execute_reply_tool`，所以权限、钩子、超时、脱敏、失败软提示、
        图片附件与 compact 历史始终是同一条路径，也不会被执行两次。
        """
        from neobot_app.reply.agno_adapter import AgnoToolBridge

        inner = reply_toolset.executor
        orchestrator = self
        executor_bridge: Any = None

        class _OrchestratorExecutor:
            """Agno 侧看到的「执行器」：只转发到 :meth:`execute_reply_tool`，不缓存、不重试。

            失败与否不靠抛异常表达：``execute_reply_tool`` 已经把失败文案写好，并交给
            tool.call.after 与 compact 历史，这里照原样回填给模型即可。
            """

            async def execute(self, name: str, args: dict) -> str:
                if event.is_terminal:
                    return "本轮已结束，未执行工具。"
                # 当前 tool_call_id 由 Agno 在调用前写入（同一时刻只执行一条工具调用）
                result, _tool_error, _safe_result, image_parts = (
                    await orchestrator.execute_reply_tool(
                        name,
                        args,
                        event=event,
                        queue=queue,
                        queue_copy=queue_copy,
                        queue_key=queue_key,
                        iteration=iteration,
                        tool_call_id=str(executor_bridge.current_call_id or ""),
                        reply_toolset=reply_toolset,
                        tool_name_by_call_id=tool_name_by_call_id,
                        tool_failure_streak=tool_failure_streak,
                        silent_remaining=silent_remaining,
                        reset_silent_deadline=reset_silent_deadline,
                    )
                )
                if image_parts:
                    batch_image_parts.extend(image_parts)
                if _tool_error is not None:
                    failures = tool_failure_streak.get(orchestrator._tool_failure_key(name, args), 0)
                    hint = orchestrator._tool_repeat_failure_hint(name, failures) if failures >= _TOOL_FAILURE_HINT_AFTER else ""
                    return f"工具调用失败：{_tool_error}\n{hint}".rstrip()
                return str(result)

            def approval_required_tools(self) -> set[str]:
                source = getattr(inner, "approval_required_tools", None)
                return set(source()) if callable(source) else set()

            async def resolve_tool_approval(self, name: str, args: dict) -> tuple[bool, str]:
                source = getattr(inner, "resolve_tool_approval", None)
                if callable(source):
                    return await source(name, args)
                return False, f"工具 {name} 需要人工确认，但执行器不支持审批"

            def definitions(self) -> list[dict]:
                # 真执行器自己带 definitions；测试用的简化执行器把工具表放在
                # toolset 上，两种形态都要能取到，避免工具表为空导致整轮失败。
                source = getattr(inner, "definitions", None)
                if callable(source):
                    return source()
                fallback = getattr(reply_toolset, "definitions", None)
                return fallback() if callable(fallback) else []

            def consume_tools_dirty(self) -> bool:
                dirty = getattr(inner, "consume_tools_dirty", None)
                return bool(dirty()) if callable(dirty) else False

        executor = _OrchestratorExecutor()
        # 执行器可以声明哪些工具需要人工确认；未声明时保持全部直通。
        approval = getattr(inner, "approval_required_tools", None)
        approval_required = frozenset(approval()) if callable(approval) else None
        executor_bridge = AgnoToolBridge(
            executor,
            approval_required=approval_required,
            approval_resolver=executor.resolve_tool_approval,
        )
        return executor_bridge

    def _record_tool_call_history(
        self,
        *,
        event: ReplyEvent,
        queue: MessageQueue,
        queue_copy: MessageQueue,
        queue_key: str,
        name: str,
        arguments: dict,
        result: object,
        ok: bool,
        error: str | None,
        call_id: str,
        compact: bool = True,
    ) -> None:
        """记录一次非发送工具调用（compact 显示 + 完整数据落库）。

        入队是为了回复管线重置后仍能看到「刚才调过什么工具」；显示只保留工具名
        与成败，arguments/result 的完整数据仍随条目和 MessageData 保留。
        入队/落库失败只记日志，绝不影响工具执行结果。
        """
        conv_ref = event.conversation_ref
        if conv_ref is None:
            return
        record = SelfSentToolCall(
            name=name,
            arguments=dict(arguments),
            result={"ok": True, "value": result} if ok else {"ok": False, "error": error or ""},
            ok=ok,
            compact=compact,
            call_id=call_id,
        )
        try:
            queue.push_tool_call(queue_key, record)
            if queue_copy is not None and queue_copy is not queue:
                queue_copy.push_tool_call(queue_key, record)
        except Exception as exc:
            self._logger.warning(
                "工具调用未写入会话上下文",
                event="tool.history_queue_failed",
                event_id=event.event_id,
                tool=name,
                error_type=type(exc).__name__,
                error=_redacted_error_text(exc),
            )
            return
        try:
            self._sender.schedule_persist_tool_call(
                conv_ref, record, bot_account=bot_account_for_event(event, self._config)
            )
        except Exception as exc:
            self._logger.warning(
                "工具调用未排入落盘",
                event="tool.history_persist_failed",
                event_id=event.event_id,
                tool=name,
                error_type=type(exc).__name__,
                error=_redacted_error_text(exc),
            )
