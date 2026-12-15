"""条目文本渲染：时间戳、消息/撤回/表情/通知/戳一戳与发送者标签。"""

from __future__ import annotations

import json
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
from neobot_app.time_context import from_epoch_seconds
from neobot_app.user_identity import display_user_id

from .common import (
    NotificationEntry,
    PokeEntry,
    QueueEntry,
    QueueEntryType,
    QueueMessage,
    ReactionEntry,
    RecallNotice,
    SelfSentToolCall,
)
from .helpers import _poke_sub_type_text

#: 历史总结 transcript 里工具调用细节的长度上限（仅在 ``verbose_tools`` 模式生效）。
#:
#: 总结的输入是「要被压掉的老消息」，参数/结果/思考都要看得见，但一条也不该无限长：
#: 搜索页、文件正文能轻松到几十万字，原样塞进去只会烧掉压缩这一次调用的上下文。
#: 默认回放（``to_text`` / diff / 增量编号串）**不**受这些上限影响 —— 那条路径只显示
#: 工具名与成败，内容根本不出现。
SUMMARY_TOOL_ARGS_MAX_CHARS = 1000
SUMMARY_TOOL_RESULT_MAX_CHARS = 1500
SUMMARY_REASONING_MAX_CHARS = 2000
#: 截断标记（与 runtime/history_summary.py 的省略号同一形态）
_TRUNCATION_MARK = "…"


def _clip(value: object, limit: int) -> str:
    """把一段文本压成单行并截到 ``limit`` 字符以内（含量化省略号，绝不超限）。"""
    text = " ".join(str(value or "").split())
    if limit <= 0 or len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[: limit - len(_TRUNCATION_MARK)].rstrip() + _TRUNCATION_MARK


def _clip_json(payload: object, limit: int) -> str:
    """dict/list 等结构化载荷 → 单行 JSON（超长截断）；已是字符串就按文本压。

    键按字典序排序：同一条目在任何时刻渲染出的 transcript 都逐字节一致（方便比对
    两次压缩的输入）；列表顺序保持原样。
    """
    if payload is None:
        return ""
    if isinstance(payload, str):
        return _clip(payload, limit)
    try:
        dumped = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):  # 不可序列化的载荷：退回文本形态，绝不抛错
        dumped = str(payload)
    return _clip(dumped, limit)


class _QueueTextMixin:
    @staticmethod
    def _format_timestamp(timestamp: Optional[int]) -> str:
        if timestamp is None:
            return "未知时间"
        dt = from_epoch_seconds(timestamp)
        return f"{dt.year}-{dt.month}-{dt.day}-{dt.hour}:{dt.minute:02d}"

    def _message_to_text(
        self,
        message: QueueMessage,
        *,
        sender_labels: Optional[Dict[int, str]] = None,
        sender_labels_by_user: Optional[Dict[str, str]] = None,
        replied_messages: Optional[List[QueueMessage]] = None,
        reply_number_resolver: Optional[Callable[[int], int]] = None,
        wrap_at_mention: bool = False,
    ) -> str:
        name = self._message_sender_label(
            message,
            sender_labels=sender_labels,
            sender_labels_by_user=sender_labels_by_user,
        )
        content = self._render_message_content(
            message,
            replied_messages=replied_messages,
            reply_number_resolver=reply_number_resolver,
            wrap_at_mention=wrap_at_mention,
        )
        return f"{name}: {content}" if content else f"{name}: [无消息内容]"

    def _recall_to_text(
        self,
        notice: RecallNotice,
        recalled_message: Optional[QueueMessage],
        *,
        sender_labels: Optional[Dict[int, str]] = None,
        sender_labels_by_user: Optional[Dict[str, str]] = None,
    ) -> str:
        if recalled_message is not None:
            return f"消息撤回: {self._message_to_text(recalled_message, sender_labels=sender_labels, sender_labels_by_user=sender_labels_by_user)}"
        message_id = notice.message_id if notice.message_id is not None else "未知"
        return f"消息撤回: [原消息不可用, message_id={message_id}]"

    @staticmethod
    def _reaction_to_text(reaction: ReactionEntry) -> str:
        from neobot_app.emoji.mapping import lookup_emoji

        emoji_info = lookup_emoji(reaction.emoji_id)
        if emoji_info is not None:
            emoji_name = emoji_info[0]
        else:
            emoji_name = f"表情#{reaction.emoji_id}"
        return (
            f"{reaction.operator_name} 回应了消息[msg_id={reaction.target_message_id}]:{emoji_name}"
        )

    @staticmethod
    def _tool_call_to_text(tool_call: SelfSentToolCall, *, verbose: bool = False) -> str:
        """工具调用的文本行。

        ``verbose=False``（默认，聊天管线上的 ``to_text`` / diff / 增量编号串用）：
        只显示工具名与成败 —— 参数与结果留在条目与存储里。

        ``verbose=True``（**历史总结 transcript 专用**，见
        ``agent_prompt._history_transcript``）：把这次的完整信息交给压缩模型 ——
        工具名、是否成功、arguments、result（失败时含错误原因）以及产生它的那轮
        assistant **思考内容**。这一批消息马上要被压成总结、随后不再渲染，细节
        只能靠这条 transcript 进总结；每条按 ``SUMMARY_*_MAX_CHARS`` 限长。
        """
        status = "成功" if tool_call.ok else "失败"
        line = f"[工具调用] {tool_call.name} {status}"
        if not verbose:
            return line
        parts = [line]
        arguments = _clip_json(dict(tool_call.arguments or {}), SUMMARY_TOOL_ARGS_MAX_CHARS)
        if arguments:
            parts.append(f"参数={arguments}")
        result = _clip_json(dict(tool_call.result or {}), SUMMARY_TOOL_RESULT_MAX_CHARS)
        if result:
            parts.append(f"结果={result}")
        reasoning = _clip(tool_call.reasoning, SUMMARY_REASONING_MAX_CHARS)
        if reasoning:
            parts.append(f"思考={reasoning}")
        return " · ".join(parts)

    @staticmethod
    def _notification_to_text(notification: NotificationEntry) -> str:
        """通知条目的统一渲染形态：`[通知:<source>] <content>`。"""
        source = str(notification.source or "unknown")
        content = " ".join(str(notification.content or "").split())
        return f"[通知:{source}] {content}" if content else f"[通知:{source}]"

    @staticmethod
    def _poke_to_text(poke: PokeEntry, *, poke_index: int = 0) -> str:
        if poke.action_text:
            text = poke.action_text
        else:
            action_desc = _poke_sub_type_text(poke.sub_type)
            sender = poke.sender_name or display_user_id(poke.user_id) or "未知用户"
            target = poke.target_name or display_user_id(poke.target_id) or "未知用户"
            text = f"{sender} 对 {target} 使用了{action_desc}"

        if poke_index == 1:
            return f"{text} [这是QQ戳一戳的消息,会让被戳的人手机轻微震动]"
        if poke_index >= 2:
            return f"{text} [戳一戳消息]"
        return text

    def sender_labels(
        self, queue_key: str | None = None, *, include_bot: bool = True
    ) -> list[str]:
        """列出队列里出现过的全部发送者显示名（昵称 / 群名片，去重）。

        用途：发送前清洗要认出模型从历史里学来的 `编号: 名字: ` 前缀。脏前缀里的
        名字**既可能是模型自己的，也可能是它刚续写出来的别人的**（报告里的
        `215: 贝拉: 要抱抱` 就是别人），所以这份集合必须覆盖本会话所有发送者，
        只收 Bot 自己是拦不住主症状的。

        queue_key 指定当前会话；省略时保留汇总所有队列的旧接口。
        同时收集实际渲染标签（含重名消歧后缀）及被回复消息作者。
        include_bot=False 时只返回别人（Bot 自己的名字由配置昵称单独提供）。
        """
        labels: list[str] = []
        seen: set[str] = set()

        def add(value: object) -> None:
            name = str(value or "").strip()
            if name and name not in seen:
                seen.add(name)
                labels.append(name)

        # No key retains the legacy aggregate API; runtime callers supply their key.
        queues = (
            self._queues.values()
            if queue_key is None
            else (self._queues.get(queue_key, ()),)
        )
        for queue in queues:
            entries = list(queue)
            rendered, by_user = self._build_sender_labels(entries)
            for entry in entries:
                messages: list[tuple[QueueMessage, Optional[Dict[int, str]]]] = []
                if entry.kind == QueueEntryType.MESSAGE and entry.message is not None:
                    messages.append((entry.message, rendered))
                    # Numbered reply lines resolve independently parsed authors by user id.
                    messages.extend((reply, None) for reply in entry.replied_messages)
                elif entry.kind == QueueEntryType.RECALL and entry.recalled_message is not None:
                    messages.append((entry.recalled_message, rendered))
                for message, by_message in messages:
                    if not include_bot and self._is_bot_message(message):
                        continue
                    sender = getattr(message, "sender", None)
                    add(getattr(sender, "nickname", None))
                    add(getattr(sender, "card", None))
                    add(self._message_sender_label(
                        message, sender_labels=by_message, sender_labels_by_user=by_user
                    ))
        return labels

    @staticmethod
    def _message_sender_name(message: QueueMessage) -> str:
        sender = message.sender
        if sender is not None and sender.nickname:
            return str(sender.nickname)
        if sender is not None and sender.card:
            return str(sender.card)
        if message.user_id is not None:
            # 全量展示身份：真实 QQ 号显示 QQ:<号>，官方 openid 显示 openid:<完整值>
            return (
                display_user_id(message.user_id, getattr(message, "neobot_channel", None))
                or "未知用户"
            )
        return "未知用户"

    def _message_sender_label(
        self,
        message: QueueMessage,
        *,
        sender_labels: Optional[Dict[int, str]] = None,
        sender_labels_by_user: Optional[Dict[str, str]] = None,
    ) -> str:
        if sender_labels is not None:
            label = sender_labels.get(id(message))
            if label:
                return label
        # 按 user_id 回退:被回复消息/撤回原文常是独立解析出的对象,
        # id() 在"深拷贝快照 + 源对象混合"场景会 miss,user_id 索引不受影响
        if sender_labels_by_user is not None and message.user_id is not None:
            label = sender_labels_by_user.get(str(message.user_id))
            if label:
                return label
        return self._message_sender_name(message)

    def _build_sender_labels(
        self, entries: List[QueueEntry]
    ) -> Tuple[Dict[int, str], Dict[str, str]]:
        """构建发送者标签:返回 (id 索引, user_id 索引) 两份映射。

        重名用户加 QQ 号后缀消歧;user_id 索引供独立解析出的
        (被回复/撤回)消息对象回退使用,保证同一发送者身份恒定。
        """
        messages = [
            entry.message
            for entry in entries
            if entry.kind == QueueEntryType.MESSAGE and entry.message is not None
        ]
        name_to_sender_ids: Dict[str, set[str]] = {}
        for message in messages:
            name = self._message_sender_name(message)
            sender_id = self._message_sender_identity(message)
            name_to_sender_ids.setdefault(name, set()).add(sender_id)

        duplicate_names = {
            name
            for name, sender_ids in name_to_sender_ids.items()
            if len(sender_ids) > 1
        }
        labels: Dict[int, str] = {}
        labels_by_user: Dict[str, str] = {}
        for message in messages:
            name = self._message_sender_name(message)
            if name in duplicate_names and message.user_id is not None:
                label = f"{name}({message.user_id})"
                labels[id(message)] = label
                labels_by_user.setdefault(str(message.user_id), label)
            else:
                labels[id(message)] = name
                if message.user_id is not None:
                    labels_by_user.setdefault(str(message.user_id), name)
        return labels, labels_by_user

    def _build_new_duplicate_notes(
        self,
        *,
        previous_entries: List[QueueEntry],
        new_entries: List[QueueEntry],
        context_entries: List[QueueEntry],
    ) -> List[str]:
        previous_messages = [
            entry.message
            for entry in previous_entries
            if entry.kind == QueueEntryType.MESSAGE and entry.message is not None
        ]
        new_messages = [
            entry.message
            for entry in new_entries
            if entry.kind == QueueEntryType.MESSAGE and entry.message is not None
        ]
        if not previous_messages or not new_messages:
            return []

        previous_by_name: Dict[str, Dict[str, QueueMessage]] = {}
        new_by_name: Dict[str, Dict[str, QueueMessage]] = {}

        for message in previous_messages:
            name = self._message_sender_name(message)
            previous_by_name.setdefault(name, {})[self._message_sender_identity(message)] = message
        for message in new_messages:
            name = self._message_sender_name(message)
            new_by_name.setdefault(name, {})[self._message_sender_identity(message)] = message

        notes: List[str] = []
        for name in sorted(set(previous_by_name) & set(new_by_name)):
            previous_senders = previous_by_name[name]
            new_senders = new_by_name[name]
            if not set(new_senders) - set(previous_senders):
                continue
            for message in previous_senders.values():
                if message.user_id is None:
                    continue
                notes.append(f'之前的"{name}"是QQ号为{message.user_id}的')
        return notes
