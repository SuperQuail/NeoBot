"""把消息负载渲染成纯文本（发送记录与后端历史去重共用同一口径）。

发送侧记录的是「模型可见的正文」：文本段原样拼接，媒体/卡片写占位符，
``at`` / ``mention`` / ``reply`` 跳过（它们不是正文，且后端历史里的 CQ 码
也不该参与文本比较）。
"""

from __future__ import annotations

from typing import Any

#: 非文本段的占位符；未列出的类型用 ``[<type>]`` 兜底。
PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "record": "[语音]",
    "audio": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "face": "[表情]",
    "forward": "[合并转发]",
    "markdown": "[Markdown]",
    "official_markdown": "[Markdown]",
    "json": "[卡片]",
    "xml": "[卡片]",
}

#: 这些段不进入正文（与 chatstream 的 @ / 引用跳过口径一致）。
SKIP_TYPES = frozenset({"at", "mention", "reply"})


def _segment_type(segment: Any) -> tuple[str, Any]:
    if isinstance(segment, dict):
        value = segment.get("type")
        data = segment.get("data")
    else:
        value = getattr(segment, "type", None)
        data = getattr(segment, "data", None)
    value = getattr(value, "value", value)
    return str(value or ""), data


def render_message_text(payload: Any) -> str:
    """把字符串 / 段列表渲染为纯文本；无法识别的段用 ``[<type>]`` 占位。"""
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, (dict,)) or hasattr(payload, "type"):
        payload = [payload]
    parts: list[str] = []
    for segment in payload:  # type: ignore[union-attr]
        if isinstance(segment, str):
            parts.append(segment)
            continue
        segment_type, data = _segment_type(segment)
        if segment_type in SKIP_TYPES:
            continue
        if segment_type == "text":
            text = data.get("text") if isinstance(data, dict) else getattr(data, "text", None)
            if text is not None:
                parts.append(str(text))
            continue
        parts.append(PLACEHOLDERS.get(segment_type, f"[{segment_type or '消息'}]"))
    return "".join(parts)


__all__ = ["PLACEHOLDERS", "SKIP_TYPES", "render_message_text"]
