"""技能层外发记录助手：把「技能真的发出去了什么」写回会话历史。

技能直发（`image_send` / `sandbox_manager` / `sticker` / `onebot__call` /
群管理 / 好友管理）都绕过了 `ReplySender`，历史上原本没有任何痕迹，模型下一轮
不知道自己已经发过图/发过文件/踢过人，于是反复重发与重复操作。

这里只做两件事：把技能参数解析成目标会话，然后交给唯一的外发记录入口
:func:`neobot_app.message.history_recorder.record_sent_action`。记录器优先取
当前工具调用上下文（回复管线注入，自带源队列 + 管线快照 + 真实 `call_id`），
其次才用技能持有的进程级记录器 —— 两条路写出来的历史形态完全一致。
"""

from __future__ import annotations

from typing import Any

from neobot_contracts.models import ConversationRef

from neobot_app.message.history_recorder import (
    SentAction,
    conversation_target_label,
    record_sent_action,
    sent_action_note,
)

#: 不写进「可见参数」的键：内部注入键与超长正文字段。
_HIDDEN_KEYS = frozenset({"pipeline_key", "_tool_call_id", "_numbering_mapping"})


def conversation_from_args(args: Any, *, default_key: str = "") -> ConversationRef | None:
    """从技能参数解析目标会话：显式 group_id/user_id 优先，其次 `pipeline_key`。"""
    payload = args if isinstance(args, dict) else {}
    group_id = str(payload.get("group_id") or "").strip()
    if group_id:
        return ConversationRef(kind="group", id=group_id)
    user_id = str(payload.get("user_id") or "").strip()
    if user_id:
        return ConversationRef(kind="private", id=user_id)
    raw = str(payload.get("pipeline_key") or default_key or "").strip()
    if not raw:
        return None
    if ":" in raw:
        kind, _, ident = raw.partition(":")
    else:
        kind, ident = "group", raw
    if kind not in {"group", "private"} or not ident:
        return None
    return ConversationRef(kind=kind, id=ident)


def record_skill_send(
    *,
    tool: str,
    action: str = "",
    args: Any = None,
    text: str = "",
    target: str = "",
    artifacts: tuple[str, ...] = (),
    origin: str = "",
    recorder: Any = None,
    conversation: ConversationRef | None = None,
) -> str:
    """记录一次技能直发；返回写进历史的注记（未记录时返回空串）。

    注记同时可以被技能塞进工具回执（`{"ok": true, "sent": "你通过 … 发送了：…"}`），
    让本轮与下一轮都能一眼看到「通过什么动作发到了哪里、发了什么」。
    """
    resolved = conversation or conversation_from_args(args)
    visible: dict[str, Any] = {}
    if isinstance(args, dict):
        visible = {
            str(key): value
            for key, value in args.items()
            if str(key) not in _HIDDEN_KEYS and not str(key).startswith("_")
        }
    sent = SentAction(
        tool=tool,
        conversation=resolved,
        action=action,
        target=str(target or "") or conversation_target_label(resolved),
        text=str(text or ""),
        arguments=visible,
        artifacts=tuple(str(item) for item in artifacts if item),
        origin=str(origin or f"skill:{tool}"),
    )
    recorded = record_sent_action(sent, recorder=recorder)
    return sent_action_note(sent) if recorded else ""


__all__ = ["conversation_from_args", "record_skill_send"]
