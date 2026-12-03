"""消息事件取昵称 / 取正文的小工具。"""

from __future__ import annotations

from typing import Any
from neobot_modloader.message import Message


def _sender_names(message: Any) -> tuple[str, str]:
    """读取消息携带的群名片和账号昵称。"""
    sender = getattr(message, "sender", None)
    if sender is None and isinstance(message, dict):
        sender = message.get("sender")
    if sender is None:
        return "", ""
    if isinstance(sender, dict):
        return str(sender.get("card") or ""), str(sender.get("nickname") or "")
    return str(getattr(sender, "card", None) or ""), str(getattr(sender, "nickname", None) or "")


def _sender_name(message: Any) -> str:
    card, nickname = _sender_names(message)
    return card or nickname


def _event_text(event: Any) -> str:
    try:
        return Message(event).to_chain().exclude("at", "reply").plain_text
    except Exception:
        if isinstance(event, dict):
            return str(event.get("raw_message") or "")
        return ""
