"""机器人自身发言的合成消息构造。

``ReplySender`` 与 ``SentHistoryRecorder`` 都要把「已经发出去的一段文本」
变成可入队的消息对象。两处各写一份会漂移（例如群 ID 的 openid 处理、合成
消息 id 的递减规则），因此统一放在这里：

- 合成消息 id 用严格递减的负数（与后端真实 id 不同源，天然不撞号）；
- ``self_id`` 与 ``user_id`` 同值，历史回放时 ``is_bot_message`` 不依赖账号
  集合也能认出「这是我自己发的」；
- 群 ID 可能是官方 openid 字符串，原样透传，绝不 ``int()``。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from neobot_contracts.models import ConversationRef

from .queue import SelfSentToolCall

#: 合成消息 id 的高水位（严格递减，避免同一微秒内多条撞号）。
_LAST_SELF_SENT_ID = 0


def next_self_sent_message_id() -> int:
    """生成严格递减的负数合成消息 id。"""
    global _LAST_SELF_SENT_ID
    candidate = -int(time.time() * 1_000_000)
    if candidate >= _LAST_SELF_SENT_ID:
        candidate = _LAST_SELF_SENT_ID - 1
    _LAST_SELF_SENT_ID = candidate
    return candidate


def self_sent_event_id(message_id: int) -> str:
    """Bot 自身消息落库用的 event_id。"""
    return f"self:{message_id}"


def text_sha256_16(text: str) -> str:
    """原始文本的短哈希（用于重启恢复时与后端历史判重）。"""
    return hashlib.sha256(str(text).strip().encode("utf-8")).hexdigest()[:16]


def build_self_sent_message(
    conv_ref: ConversationRef,
    text: str,
    synthetic_msg_id: int,
    *,
    bot_qq: int,
    bot_name: str,
) -> Any:
    """把一段 Bot 自身发言构造为可入队的消息对象。"""
    from neobot_adapter.model.basic import PostMessageMessagesender
    from neobot_adapter.model.message import (
        GroupMessage,
        MessageSegment,
        MessageTypeEnum,
        PrivateMessage,
    )

    message_segments = [MessageSegment(type="text", data={"text": text})]
    sender = PostMessageMessagesender(user_id=bot_qq, nickname=bot_name)

    if conv_ref.kind == "group":
        return GroupMessage(
            message_type=MessageTypeEnum.group,
            message_id=synthetic_msg_id,
            self_id=bot_qq,
            user_id=bot_qq,
            message=message_segments,
            raw_message=text,
            group_id=str(conv_ref.id) if conv_ref.id else 0,
            sender=sender,
        )
    return PrivateMessage(
        message_type=MessageTypeEnum.private,
        message_id=synthetic_msg_id,
        self_id=bot_qq,
        user_id=bot_qq,
        message=message_segments,
        raw_message=text,
        sender=sender,
    )


def tool_call_payload(tool_call: SelfSentToolCall | None) -> dict[str, Any] | None:
    """工具元数据 → storage 契约里的不透明 dict（IncomingMessage.tool_call）。"""
    if tool_call is None:
        return None
    payload = {
        "name": tool_call.name,
        "arguments": dict(tool_call.arguments or {}),
        "result": dict(tool_call.result or {}),
        "ok": bool(tool_call.ok),
        "compact": bool(tool_call.compact),
        "call_id": str(tool_call.call_id or ""),
    }
    # meta 只在有内容时落库：空 meta 不改变既有 tool_call 载荷的形态。
    if tool_call.meta:
        payload["meta"] = dict(tool_call.meta)
    return payload


__all__ = [
    "build_self_sent_message",
    "next_self_sent_message_id",
    "self_sent_event_id",
    "text_sha256_16",
    "tool_call_payload",
]
