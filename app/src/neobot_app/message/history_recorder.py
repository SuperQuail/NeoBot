"""把命令/插件真实发出的消息写入会话上下文。

背景：`CommandService._send_text` 与插件 `ctx.send` 都直接调用适配器，
消息不经过 `ReplySender` 的统一入队通道，因此既不在 `MessageQueue` 也不在
`MessageData`。模型下一轮只看得到用户说了什么、看不到工具/命令已经回复了
什么，容易出现「插件查完一次、模型又查一次」的重复动作。

本模块只做一件事：把「已经真实发出去的一段文本」按 Bot 自身发言写回队列
并异步落盘。它与 `ReplySender` 共用 `message.self_sent` 的合成消息构造，
因此历史重建、队列裁剪与去重口径完全一致。

不变量：

- `record()` 同步返回且**永不抛异常**：写历史失败不能反噬发送路径；
- 落盘调度为后台任务，调用方不等待数据库；
- 关闭开关只影响之后的消息，不回滚已写入的历史。
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

from neobot_contracts.models import ConversationRef, IncomingMessage
from neobot_contracts.ports.history import SentRecord
from neobot_contracts.time_context import now_utc

from neobot_app.bot_accounts import primary_bot_account
from neobot_app.message.queue import SelfSentToolCall
from neobot_app.message.self_sent import (
    build_self_sent_message,
    next_self_sent_message_id,
    self_sent_event_id,
    tool_call_payload,
)
from neobot_app.observability.log_records import redact_sensitive

#: `max_chars` 的有效区间；0 表示不截断（不建议，但保留逃生口）。
MIN_MAX_CHARS = 200
MAX_MAX_CHARS = 20_000
DEFAULT_MAX_CHARS = 2_000
TRUNCATION_MARKER = "\n…（已截断）"


class SentHistoryRecorder:
    """命令/插件发送的上下文记录器（`SentHistoryPort` 的宿主实现）。"""

    def __init__(
        self,
        *,
        config: Any,
        group_queue: Any,
        friend_queue: Any,
        uow_factory: Any = None,
        logger: Any = None,
        bot_name: str = "Bot",
    ) -> None:
        self._config = config
        self._group_queue = group_queue
        self._friend_queue = friend_queue
        self._uow_factory = uow_factory
        self._logger = logger
        self._bot_name = str(bot_name or "Bot")
        self._persist_tasks: set[asyncio.Task[None]] = set()

    # ── 对外入口 ────────────────────────────────────────────────

    def record(self, record: SentRecord) -> None:
        """写入一条发送记录；任何失败都只记日志，绝不外抛。"""
        try:
            self._record(record)
        except Exception as exc:  # pragma: no cover - 兜底：发送路径永远不能被打断
            self._log_warning(
                "发送记录未写入会话上下文",
                origin=getattr(record, "origin", ""),
                error_type=type(exc).__name__,
                error=str(exc),
            )

    async def flush(self) -> None:
        """等待所有落盘任务结束（关停/测试用）。"""
        tasks = tuple(self._persist_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ── 内部实现 ────────────────────────────────────────────────

    def _record(self, record: SentRecord) -> None:
        settings = self._settings()
        if settings is None or not bool(getattr(settings, "enabled", True)):
            self._log_drop(record, "disabled")
            return
        if record.kind == "command" and not bool(getattr(settings, "record_commands", True)):
            self._log_drop(record, "commands_disabled")
            return
        if record.kind != "command":
            # 插件直发/通知的写入策略在后续改动中接入；当前版本只覆盖命令链路。
            self._log_drop(record, "kind_not_enabled")
            return

        original_text = str(record.text or "")
        if not original_text.strip():
            self._log_drop(record, "empty")
            return

        text = self._prepare_text(original_text, settings)
        queue = self._queue_for(record.conversation.kind)
        if queue is None:
            self._log_drop(record, "queue_unavailable")
            return

        message_id = next_self_sent_message_id()
        bot_qq = self._resolve_bot_account(record.bot_account)
        message = build_self_sent_message(
            record.conversation,
            text,
            message_id,
            bot_qq=bot_qq,
            bot_name=self._bot_name,
        )
        tool_call = SelfSentToolCall(
            name="send_reply",
            arguments={"text": text},
            result={
                "ok": True,
                "origin": record.origin,
                # 有真实 message_id 才代表这条记录能与后端发送回执对上；
                # 补记/拿不到回执时标 false，排障时不至于把伪造当成事实。
                "verified": record.message_id is not None,
                # 原始文本的短哈希：脱敏/截断后落库的文本与后端原文不再逐字相同，
                # 重启恢复时用它做去重，避免同一句话被恢复成两条 assistant 历史。
                # 用 strip 后的原文：chatstream 侧取后端文本也会 strip，两边口径一致。
                "text_sha256": hashlib.sha256(
                    original_text.strip().encode("utf-8")
                ).hexdigest()[:16],
                **({"message_id": str(record.message_id)} if record.message_id is not None else {}),
            },
        )
        queue.push(
            str(record.conversation.id),
            message,
            tool_call=tool_call,
            occurred_at=self._occurred_at(record),
        )
        self._schedule_persist(
            record.conversation,
            text,
            message_id,
            bot_qq=bot_qq,
            tool_call=tool_call,
            record=record,
        )

    def _settings(self) -> Any:
        chat = getattr(self._config, "chat", None)
        return getattr(chat, "sent_history", None)

    def _prepare_text(self, text: str, settings: Any) -> str:
        # 密钥脱敏先于截断：截断可能把鉴权头切成半截，先脱敏才不会残留片段。
        text = redact_sensitive(text)
        limit = self._resolve_max_chars(getattr(settings, "max_chars", DEFAULT_MAX_CHARS))
        if limit and len(text) > limit:
            text = text[:limit].rstrip() + TRUNCATION_MARKER
        return text

    @staticmethod
    def _resolve_max_chars(value: Any) -> int:
        try:
            limit = int(value)
        except (TypeError, ValueError):
            limit = DEFAULT_MAX_CHARS
        if limit < 0:
            # 负值按非法值回落默认，而不是当成「不截断」——后者会让配置手滑
            # 直接把整段命令输出灌进上下文。
            limit = DEFAULT_MAX_CHARS
        if limit == 0:
            return 0
        return max(MIN_MAX_CHARS, min(MAX_MAX_CHARS, limit))

    def _queue_for(self, kind: str) -> Any:
        return self._group_queue if kind == "group" else self._friend_queue

    def _resolve_bot_account(self, bot_account: int) -> int:
        try:
            if bot_account:
                return int(bot_account)
            return int(primary_bot_account(self._config))
        except Exception:
            return 0

    @staticmethod
    def _occurred_at(record: SentRecord) -> int | None:
        if record.occurred_at is None:
            return None
        try:
            return int(record.occurred_at.timestamp())
        except (TypeError, ValueError, OSError):
            return None

    # ── 落盘 ────────────────────────────────────────────────────

    def _schedule_persist(
        self,
        conv_ref: ConversationRef,
        text: str,
        message_id: int,
        *,
        bot_qq: int,
        tool_call: SelfSentToolCall,
        record: SentRecord,
    ) -> None:
        if self._uow_factory is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 同步上下文（测试/脚本）：只入队不落盘，与 ReplySender 口径一致。
            return
        task = loop.create_task(
            self._persist(
                conv_ref,
                text,
                message_id,
                bot_qq=bot_qq,
                tool_call=tool_call,
                record=record,
            )
        )
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def _persist(
        self,
        conv_ref: ConversationRef,
        text: str,
        message_id: int,
        *,
        bot_qq: int,
        tool_call: SelfSentToolCall,
        record: SentRecord,
    ) -> None:
        try:
            async with self._uow_factory() as uow:
                await uow.messages.save_message(
                    IncomingMessage(
                        event_id=self_sent_event_id(message_id),
                        conversation=conv_ref,
                        sender_id=str(bot_qq),
                        sender_name=self._bot_name,
                        text=text,
                        occurred_at=record.occurred_at or now_utc(),
                        tool_call=tool_call_payload(tool_call),
                    )
                )
                await uow.commit()
        except Exception as exc:
            self._log_warning(
                "发送记录未写入历史记录",
                origin=record.origin,
                message_id=message_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    # ── 日志 ────────────────────────────────────────────────────

    def _log_drop(self, record: SentRecord, reason: str) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            logger.debug(
                "发送记录已跳过",
                origin=record.origin,
                kind=record.kind,
                reason=reason,
            )
        except Exception:
            pass

    def _log_warning(self, message: str, **fields: Any) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            logger.warning(message, **fields)
        except Exception:
            pass


__all__ = ["SentHistoryRecorder"]
