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
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from neobot_contracts.models import ConversationRef, IncomingMessage
from neobot_contracts.ports.history import SentRecord
from neobot_contracts.time_context import now_utc

from neobot_app.bot_accounts import primary_bot_account
from neobot_app.message.queue import NotificationEntry, SelfSentToolCall
from neobot_app.message.self_sent import (
    build_self_sent_message,
    next_self_sent_message_id,
    self_sent_event_id,
    text_sha256_16,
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
                origin=self._safe_origin(getattr(record, "origin", "")),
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

        plugin_name = str(getattr(record, "plugin", "") or "").strip() or self._plugin_name(
            record.origin
        )
        if plugin_name and self._plugin_excluded(settings, plugin_name):
            self._log_drop(record, "plugin_excluded")
            return

        if record.kind == "command":
            if not bool(getattr(settings, "record_commands", True)):
                self._log_drop(record, "commands_disabled")
                return
        elif record.kind == "plugin":
            if not self._allow_plugin(settings, record):
                return
        elif record.kind == "note":
            if self._plugin_writes(settings) == "never":
                self._log_drop(record, "plugin_disabled")
                return
        else:
            self._log_drop(record, "unknown_kind")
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

        if record.kind == "note":
            # note 只是「让下一轮知道发生了什么」，不进 assistant 历史、不落库。
            self._push_note(record, text, queue)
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
                "origin": self._safe_origin(record.origin),
                # 有真实 message_id 才代表这条记录能与后端发送回执对上；
                # 补记/拿不到回执时标 false，排障时不至于把伪造当成事实。
                "verified": (
                    record.verified
                    if getattr(record, "verified", None) is not None
                    else record.message_id is not None
                ),
                **({"message_id": str(record.message_id)} if record.message_id is not None else {}),
            },
            # 原始文本短哈希只用于重启去重，放进 meta：tool 回执完整渲染 result，
            # 但不会把这段技术字段带进模型上下文。
            meta={"text_sha256": text_sha256_16(original_text)},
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

    def _allow_plugin(self, settings: Any, record: SentRecord) -> bool:
        """插件直发的门禁：显式覆盖 > 来源默认值 > 主动推送/工具调用抑制。"""
        if record.explicit is False:
            self._log_drop(record, "explicit_off")
            return False
        writes = self._plugin_writes(settings)
        if writes == "never":
            self._log_drop(record, "plugin_disabled")
            return False
        if record.explicit is None:
            if self._inside_reply_tool():
                # 模型已经拿到工具结果；自动记录再写一遍会重复。
                self._log_drop(record, "inside_tool_call")
                return False
            if record.proactive and not bool(
                getattr(settings, "record_proactive", False)
            ):
                self._log_drop(record, "proactive_disabled")
                return False
            if writes == "default_off":
                self._log_drop(record, "plugin_default_off")
                return False
        return True

    @staticmethod
    def _plugin_writes(settings: Any) -> str:
        value = str(
            getattr(settings, "plugin_writes", "default_off") or "default_off"
        ).strip().casefold()
        return value if value in {"default_off", "default_on", "never"} else "default_off"

    @staticmethod
    def _safe_origin(origin: str) -> str:
        """来源标记会进 tool 回执/通知块与日志：压成单行、限长、去密钥。"""
        # 先脱敏再压行/截断：先截断可能把 URL userinfo 的 @ 切掉，正则匹配不到。
        text = redact_sensitive(str(origin or ""))
        return " ".join(text.split())[:120]

    @staticmethod
    def _plugin_name(origin: str) -> str:
        text = str(origin or "").strip()
        if text.casefold().startswith("plugin:"):
            return text.split(":", 1)[1].strip()
        return ""

    @staticmethod
    def _plugin_excluded(settings: Any, plugin_name: str) -> bool:
        values = getattr(settings, "exclude_plugins", ()) or ()
        wanted = plugin_name.strip().casefold()
        return any(str(item).strip().casefold() == wanted for item in values)

    @staticmethod
    def _inside_reply_tool() -> bool:
        try:
            from neobot_app.agent_tools.invocation import CURRENT_REPLY_TOOL
        except Exception:  # pragma: no cover - 独立使用记录器时不应因工具模块失败
            return False
        scope = CURRENT_REPLY_TOOL.get()
        return bool(scope is not None and getattr(scope, "active", False))

    def _push_note(self, record: SentRecord, text: str, queue: Any) -> None:
        push = getattr(queue, "push_notification", None)
        if not callable(push):
            self._log_drop(record, "queue_unavailable")
            return
        try:
            push(
                str(record.conversation.id),
                NotificationEntry(
                    source=self._safe_origin(record.origin) or "plugin", content=text
                ),
                occurred_at=self._occurred_at(record),
            )
        except Exception as exc:  # pragma: no cover - 通知队列自身保证不抛
            self._log_warning(
                "插件 note 未写入会话上下文",
                origin=self._safe_origin(record.origin),
                error_type=type(exc).__name__,
                error=str(exc),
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
                origin=self._safe_origin(record.origin),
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
                origin=self._safe_origin(record.origin),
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


@dataclass
class PendingSentBatch:
    """一次入站事件处理期间的发送记录批次。

    事件入口先派发插件钩子、后把用户消息推入队列；插件在钩子里发出的回复
    必须先暂存，等队列 push 之后再统一写入，transcript 才不会倒序。
    """

    records: list[SentRecord] = field(default_factory=list)
    open: bool = True
    #: 事件被插件消费：该批次不写上下文（包括显式记录与晚到的后台发送）。
    dropped: bool = False
    token: Any = field(default=None, repr=False)


CURRENT_SENT_BATCH: ContextVar[PendingSentBatch | None] = ContextVar(
    "sent_history_batch", default=None
)


class SentHistoryRouter:
    """可重绑定的发送历史端口。

    插件运行时在软重启时被复用，而记录器随队列重建；插件上下文如果直接持有
    记录器就会指向旧队列。这里让插件拿到稳定的路由对象，每次构建把新记录器
    ``bind`` 进来即可。
    """

    def __init__(self) -> None:
        self._target: Any = None

    def bind(self, target: Any) -> None:
        self._target = target

    def begin_batch(self) -> PendingSentBatch:
        """开始一次入站事件的发送记录批次（在插件钩子派发之前调用）。"""
        batch = PendingSentBatch()
        batch.token = CURRENT_SENT_BATCH.set(batch)
        return batch

    def flush_batch(self, batch: PendingSentBatch | None) -> None:
        """关闭批次并写入（在用户消息入队之后调用）。

        入口管线同步 flush；插件后台任务继承的是同一个批次对象，关闭后调
        ``record`` 会直接写入，不会丢记录。
        """
        if batch is None:
            return
        batch.open = False
        token, batch.token = batch.token, None
        if token is not None:
            try:
                CURRENT_SENT_BATCH.reset(token)
            except ValueError:  # pragma: no cover - 跨上下文 flush 的兜底
                pass
        if not batch.dropped:
            for record in batch.records:
                self._forward(record)
        batch.records.clear()

    def record(self, record: SentRecord) -> None:
        batch = CURRENT_SENT_BATCH.get()
        if batch is not None:
            if batch.dropped:
                return
            if batch.open:
                batch.records.append(record)
                return
        self._forward(record)

    def _forward(self, record: SentRecord) -> None:
        target = self._target
        if target is None:
            return
        try:
            target.record(record)
        except Exception:  # pragma: no cover - 目标实现自身保证不抛
            pass


__all__ = ["PendingSentBatch", "SentHistoryRecorder", "SentHistoryRouter"]
