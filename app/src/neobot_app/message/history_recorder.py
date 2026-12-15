"""把命令/插件真实发出的消息写入会话上下文，并承载统一外发记录入口。

背景：`CommandService._send_text` 与插件 `ctx.send` 都直接调用适配器，
消息不经过 `ReplySender` 的统一入队通道，因此既不在 `MessageQueue` 也不在
`MessageData`。模型下一轮只看得到用户说了什么、看不到工具/命令已经回复了
什么，容易出现「插件查完一次、模型又查一次」的重复动作。

同一个缺口也存在于所有「技能直发 / OneBot 通用动作 / 管理动作 / 命令图片 /
凭据提示」旁路上：它们绕过了 `ReplySender`，模型下一轮完全不知道自己刚刚发过
什么。因此本模块同时提供**唯一的外发记录入口** :func:`record_sent_action`：
任何真实发送点只需构造一条 :class:`SentAction`，由它决定写哪个队列、怎样重建
工具调用、以及那句「你通过 <工具/动作>（<目标>）发送了：<内容摘要>」注记。

本模块与 `ReplySender` 共用 `message.self_sent` 的合成消息构造，因此历史重建、
队列裁剪与去重口径完全一致。

不变量：

- `record()` / `record_action()` 同步返回且**永不抛异常**：写历史失败不能反噬发送路径；
- 落盘调度为后台任务，调用方不等待数据库；
- 关闭开关只影响之后的消息，不回滚已写入的历史。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Iterator

from neobot_contracts.models import ConversationRef, IncomingMessage
from neobot_contracts.ports.history import SentRecord
from neobot_contracts.time_context import now_utc

from neobot_app.bot_accounts import primary_bot_account
from neobot_app.utils.redaction import redacted_error_text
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
#: 外发动作摘要写回历史时的最大长度（既要看得见，也不能把上下文撑爆）。
MAX_SENT_ACTION_CHARS = 300


# ── 统一外发记录：SentAction / 注记 / 宿主 ────────────────────────────


@dataclass(frozen=True, slots=True)
class SentAction:
    """一次「Bot 真的发出去了」的动作（发消息、发图、发文件、戳一戳、群管理…）。

    任何绕过 `ReplySender` 的发送点都必须构造一条 `SentAction` 交给
    :func:`record_sent_action`：注记会写回会话历史，下一轮模型读到的就是
    「你通过 onebot__call·send_group_msg（群 123）发送了：今晚九点集合」。
    """

    #: 模型实际调用的工具名（如 onebot__call / image_send__send_image / poke_user）。
    tool: str
    #: 目标会话；None 表示由记录器当前绑定的会话决定。
    conversation: ConversationRef | None = None
    #: 工具内部的子动作（如 send_group_msg / group_poke / kick）。
    action: str = ""
    #: 目标描述（如「群 123456」「用户 QQ 789」）。
    target: str = ""
    #: 真实发出去的内容（正文 / 图片索引 / 动作描述），进历史正文。
    text: str = ""
    #: 可见参数：重建 assistant.tool_calls 时原样回放。
    arguments: Mapping[str, Any] = field(default_factory=dict)
    #: 产物索引（temp 图库 id、file: 路径、沙箱文件路径…），写进回执。
    artifacts: tuple[str, ...] = ()
    ok: bool = True
    #: 真实 tool_call id（由工具调用上下文补齐，保证与 Agno session 一致）。
    call_id: str = ""
    message_id: str | int | None = None
    bot_account: int = 0
    occurred_at: datetime | None = None
    #: 来源标记（如 skill:onebot / system:credential_notice），写进回执便于排障。
    origin: str = ""


def _one_line(value: Any, limit: int = 0) -> str:
    """压成单行并按需截断：注记不能带换行，也不能无限长。"""
    text = " ".join(str(value or "").split())
    if limit and len(text) > limit:
        return text[:limit] + "…"
    return text


def conversation_target_label(conversation: Any) -> str:
    """会话的短标签（写进注记的「（目标）」）：`群 123` / `私聊 456`。"""
    if conversation is None:
        return ""
    kind = "群" if str(getattr(conversation, "kind", "")) == "group" else "私聊"
    return f"{kind} {getattr(conversation, 'id', '')}"


def sent_action_note(action: SentAction) -> str:
    """「你通过 <工具/动作>（<目标>）发送了：<内容摘要>」——写回历史的那句话。"""
    what = _one_line(action.tool, 64) or "工具"
    action_name = _one_line(action.action, 64)
    # 工具名本身已经带着动作（image_send__send_image）时不再重复一次动作名。
    leaf = what.rsplit("__", 1)[-1]
    if action_name and action_name not in {what, leaf}:
        what = f"{what}·{action_name}"
    target = _one_line(action.target, 64)
    where = f"（{target}）" if target else ""
    body = _one_line(action.text, MAX_SENT_ACTION_CHARS)
    if not body:
        body = "、".join(_one_line(item, MAX_SENT_ACTION_CHARS) for item in action.artifacts if item)
    if not body:
        body = action_name or "（无正文）"
    return f"你通过 {what}{where}发送了：{body}"


def sent_action_tool_call(action: SentAction, note: str) -> SelfSentToolCall:
    """把一条外发动作变成可重建的 self-sent 工具调用（full 显示）。

    重建后模型看到的是 assistant.tool_calls(<真实工具名>{<真实参数>}) + tool
    回执 `{"ok": true, "sent": "你通过 … 发送了：…"}`：工具形状负责不教坏模型
    （不示范纯文本发言），回执里的注记负责让内容一眼可见。
    """
    arguments: dict[str, Any] = dict(action.arguments or {})
    action_name = _one_line(action.action, 64)
    if action_name:
        arguments.setdefault("action", action_name)
    target = _one_line(action.target, 64)
    if target:
        arguments.setdefault("target", target)
    result: dict[str, Any] = {"ok": bool(action.ok), "sent": note}
    if action.artifacts:
        result["artifacts"] = [_one_line(item, MAX_SENT_ACTION_CHARS) for item in action.artifacts]
    if action.message_id is not None:
        result["message_id"] = str(action.message_id)
    origin = _one_line(action.origin, 120)
    if origin:
        result["origin"] = origin
    return SelfSentToolCall(
        name=_one_line(action.tool, 64) or "send_reply",
        arguments=arguments,
        result=result,
        ok=bool(action.ok),
        compact=False,
        call_id=str(action.call_id or ""),
    )


class SentActionLog:
    """绑定「一个队列 + 一个会话」的外发记录宿主（统一记录入口的实现）。

    入队（+ 管线快照）→ 后台落盘。`record_action` 永不抛异常：写历史失败绝不能
    反噬发送路径。`ReplySender` / `SentHistoryRecorder` 都只是它的宿主外壳。
    """

    def __init__(
        self,
        *,
        queue: Any = None,
        queue_key: str = "",
        kind: str = "",
        snapshot: Any = None,
        bot_name: str = "Bot",
        bot_account: int = 0,
        persist: Any = None,
        logger: Any = None,
        max_chars: int = DEFAULT_MAX_CHARS,
    ) -> None:
        self._queue = queue
        self._queue_key = str(queue_key or "")
        self._kind = str(kind or "")
        self._snapshot = snapshot
        self._bot_name = str(bot_name or "Bot")
        self._bot_account = int(bot_account or 0)
        self._persist = persist
        self._logger = logger
        self._max_chars = int(max_chars or 0)

    def record_action(self, action: SentAction) -> bool:
        try:
            return self._record(action)
        except Exception as exc:  # pragma: no cover - 兜底：发送路径永不被打断
            self._warn("外发动作未写入会话上下文", action=action, exc=exc)
            return False

    # ── 内部 ──

    def _record(self, action: SentAction) -> bool:
        conversation = action.conversation or self._default_conversation()
        if conversation is None or not str(action.tool or "").strip():
            return False
        queue = self._queue
        if queue is None:
            return False
        if self._kind and conversation.kind and conversation.kind != self._kind:
            # 只持有本 kind 的队列：跨 kind 写错队列比不写更糟。
            self._warn("外发动作与记录器队列类型不匹配，已跳过", action=action)
            return False
        note = sent_action_note(action)
        text = self._prepare_text(str(action.text or "")) or note
        tool_call = sent_action_tool_call(action, note)
        message_id = next_self_sent_message_id()
        message = build_self_sent_message(
            conversation,
            text,
            message_id,
            bot_qq=self._resolve_account(action.bot_account),
            bot_name=self._bot_name,
        )
        key = str(conversation.id)
        occurred_at = self._occurred_at(action)
        queue.push(key, message, tool_call=tool_call, occurred_at=occurred_at)
        snapshot = self._snapshot
        if snapshot is not None and snapshot is not queue and self._snapshot_key(key):
            snapshot.push(key, message, tool_call=tool_call, occurred_at=occurred_at)
        if self._persist is not None:
            self._persist(conversation, text, message_id, tool_call)
        mark_sent_action_recorded()
        return True

    def _snapshot_key(self, key: str) -> bool:
        """管线快照是「单个会话」的克隆：只有同一个会话键才同步入快照。"""
        return bool(self._queue_key) and key == self._queue_key

    def _default_conversation(self) -> ConversationRef | None:
        if self._queue_key and self._kind:
            return ConversationRef(kind=self._kind, id=self._queue_key)
        return None

    def _prepare_text(self, text: str) -> str:
        """脱敏先于截断：先把密钥擦掉，再按上限切短。"""
        cleaned = redact_sensitive(str(text or ""))
        if self._max_chars and len(cleaned) > self._max_chars:
            cleaned = cleaned[: self._max_chars].rstrip() + TRUNCATION_MARKER
        return cleaned

    def _resolve_account(self, bot_account: int) -> int:
        return int(bot_account) or self._bot_account

    @staticmethod
    def _occurred_at(action: SentAction) -> int | None:
        if action.occurred_at is None:
            return None
        try:
            return int(action.occurred_at.timestamp())
        except (TypeError, ValueError, OSError):
            return None

    def _warn(self, message: str, *, action: SentAction, exc: Exception | None = None) -> None:
        logger = self._logger
        if logger is None:
            return
        fields: dict[str, Any] = {"tool": action.tool, "action": action.action}
        if exc is not None:
            fields["error_type"] = type(exc).__name__
            fields["error"] = redacted_error_text(exc)
        try:
            logger.warning(message, **fields)
        except Exception:
            pass


# ── 工具调用上下文：注入记录器 + 真实 call_id ──────────────────────────


@dataclass
class SentActionScope:
    """一次工具调用期间的外发记录上下文。

    `recorder` 由回复管线注入（自带源队列 + 管线快照，跨会话发送也能落对队列）；
    `call_id` 是 Agno 写进 session 的真实 tool_call id，用来让重建历史里的
    `tool_call_id` 与会话一致（否则 `known_prefix` 失配，整段历史被重复投喂）；
    `recorded` 统计本次调用期间是否已有外发/自身发言记录（用于替代发送工具白名单）。
    """

    recorder: Any = None
    call_id: str = ""
    conversation: Any = None
    recorded: int = 0


CURRENT_SENT_ACTION_SCOPE: ContextVar[SentActionScope | None] = ContextVar(
    "sent_action_scope", default=None
)


@contextmanager
def sent_action_scope(
    *, recorder: Any = None, call_id: str = "", conversation: Any = None
) -> Iterator[SentActionScope]:
    """在一次工具调用期间绑定外发记录器、真实 call_id 与当前会话。"""
    scope = SentActionScope(
        recorder=recorder, call_id=str(call_id or ""), conversation=conversation
    )
    token = CURRENT_SENT_ACTION_SCOPE.set(scope)
    try:
        yield scope
    finally:
        CURRENT_SENT_ACTION_SCOPE.reset(token)


def current_sent_action_scope() -> SentActionScope | None:
    return CURRENT_SENT_ACTION_SCOPE.get()


def current_sent_action_call_id() -> str:
    """当前工具调用的真实 call_id（不在工具调用内时为空串）。"""
    scope = CURRENT_SENT_ACTION_SCOPE.get()
    return str(scope.call_id or "") if scope is not None else ""


def mark_sent_action_recorded() -> None:
    """标记「本次工具调用已经写过自己的发言记录」。"""
    scope = CURRENT_SENT_ACTION_SCOPE.get()
    if scope is not None:
        scope.recorded += 1


def record_sent_action(action: SentAction, *, recorder: Any = None) -> bool:
    """**统一外发记录入口**：把「刚刚真的发出去了什么」写回会话历史。

    解析顺序：当前工具调用上下文（回复管线注入，自带队列/快照/真实 call_id）
    → 调用方显式传入的 `recorder`（技能持有的进程级记录器）→ 放弃（返回 False）。
    任何异常都只记日志，绝不反噬发送路径。
    """
    scope = CURRENT_SENT_ACTION_SCOPE.get()
    target = (scope.recorder if scope is not None else None) or recorder
    if target is None:
        return False
    resolved = action
    if scope is not None and scope.call_id and not action.call_id:
        resolved = replace(resolved, call_id=scope.call_id)
    if scope is not None and scope.conversation is not None and resolved.conversation is None:
        # 动作类记录（戳一戳 / 群管理）不必自己拼会话：工具调用上下文知道当前会话。
        resolved = replace(resolved, conversation=scope.conversation)
    before = scope.recorded if scope is not None else 0
    try:
        recorded = bool(target.record_action(resolved))
    except Exception:  # pragma: no cover - 宿主实现自身保证不抛
        return False
    if recorded and scope is not None and scope.recorded == before:
        scope.recorded += 1
    return recorded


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
                error=redacted_error_text(exc),
            )

    def record_action(self, action: SentAction) -> bool:
        """记录一次外发动作（技能直发 / OneBot 动作 / 管理动作…）。

        与 `record()` 共用同一个队列 + 落盘通道，但不受命令/插件来源策略约束：
        这些动作都是模型自己做的，历史里必须有痕迹。永不抛异常。
        """
        try:
            if action.conversation is None:
                self._log_drop_action(action, "no_conversation")
                return False
            settings = self._settings()
            if settings is not None and not bool(getattr(settings, "enabled", True)):
                self._log_drop_action(action, "disabled")
                return False
            queue = self._queue_for(action.conversation.kind)
            if queue is None:
                self._log_drop_action(action, "queue_unavailable")
                return False
            log = SentActionLog(
                queue=queue,
                kind=action.conversation.kind,
                bot_name=self._bot_name,
                bot_account=self._resolve_bot_account(action.bot_account),
                persist=self._persist_action,
                logger=self._logger,
                max_chars=self._resolve_max_chars(
                    getattr(settings, "max_chars", DEFAULT_MAX_CHARS)
                ),
            )
            return log.record_action(action)
        except Exception as exc:  # pragma: no cover - 兜底：发送路径永远不能被打断
            self._log_warning(
                "外发动作未写入会话上下文",
                tool=getattr(action, "tool", ""),
                action=getattr(action, "action", ""),
                error_type=type(exc).__name__,
                error=redacted_error_text(exc),
            )
            return False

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
            occurred_at=record.occurred_at,
            origin=record.origin,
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
                error=redacted_error_text(exc),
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

    def _persist_action(
        self,
        conv_ref: ConversationRef,
        text: str,
        message_id: int,
        tool_call: SelfSentToolCall,
    ) -> None:
        """`SentActionLog` 的落盘回调：外发动作与命令回复共用同一张表。"""
        self._schedule_persist(
            conv_ref,
            text,
            message_id,
            bot_qq=self._resolve_bot_account(0),
            tool_call=tool_call,
        )

    def _schedule_persist(
        self,
        conv_ref: ConversationRef,
        text: str,
        message_id: int,
        *,
        bot_qq: int,
        tool_call: SelfSentToolCall,
        record: SentRecord | None = None,
        occurred_at: datetime | None = None,
        origin: str = "",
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
                occurred_at=occurred_at,
                origin=origin,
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
        occurred_at: datetime | None = None,
        origin: str = "",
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
                        occurred_at=occurred_at or now_utc(),
                        tool_call=tool_call_payload(tool_call),
                    )
                )
                await uow.commit()
        except Exception as exc:
            self._log_warning(
                "发送记录未写入历史记录",
                origin=self._safe_origin(origin),
                message_id=message_id,
                error_type=type(exc).__name__,
                error=redacted_error_text(exc),
            )

    # ── 日志 ────────────────────────────────────────────────────

    def _log_drop_action(self, action: SentAction, reason: str) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            logger.debug(
                "外发动作已跳过",
                tool=getattr(action, "tool", ""),
                action=getattr(action, "action", ""),
                reason=reason,
            )
        except Exception:
            pass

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

    def record_action(self, action: SentAction) -> bool:
        """外发动作直通当前代际的记录器（不参与入站批次：动作发生在工具调用内）。"""
        target = self._target
        if target is None:
            return False
        forward = getattr(target, "record_action", None)
        if not callable(forward):
            return False
        try:
            return bool(forward(action))
        except Exception:  # pragma: no cover - 目标实现自身保证不抛
            return False


__all__ = [
    "CURRENT_SENT_ACTION_SCOPE",
    "MAX_SENT_ACTION_CHARS",
    "PendingSentBatch",
    "SentAction",
    "SentActionLog",
    "SentActionScope",
    "SentHistoryRecorder",
    "SentHistoryRouter",
    "conversation_target_label",
    "current_sent_action_call_id",
    "current_sent_action_scope",
    "mark_sent_action_recorded",
    "record_sent_action",
    "sent_action_note",
    "sent_action_scope",
    "sent_action_tool_call",
]
