"""模型上下文窗口阈值策略（群聊/私聊共用）。

判定完全以**模型提供的上下文限制**（模型目录里的 ``context_window``，经
``RegisteredModel`` 注入到 provider 的 ``context_window`` 属性）为基准：

1. 上下文估算达到窗口的 **80%** → 触发一次自动总结（复用 ``runtime/compact``
   的共享压缩链路，把较早消息压成检查点）；
2. 压缩后仍 **大于 60%** → 抛弃上下文里全部的 reasoning block（思考内容）；
3. 丢弃 reasoning 后仍 **大于 60%** → 对全部聊天消息做一次完整总结，不保留
   原始上下文（只保留 system 与一条检查点）。

这里只放纯函数/数据结构与最小副作用（就地剥 reasoning），真正的 provider
调用在编排器/压缩模块里完成，方便群聊、私聊、预热与单测共用同一套判定。
"""

from __future__ import annotations

from typing import Any

from neobot_app.reply.vision_context import visible_content_length

#: 上下文占用达到该比例触发自动总结
CONTEXT_SUMMARY_TRIGGER_RATIO = 0.8
#: 自动总结后仍高于该比例则丢弃 reasoning block；丢弃后仍高于该比例则完整总结
CONTEXT_REASONING_DROP_RATIO = 0.6

#: 这些顶层键都是模型思考内容/推理回放块，不属于对话正文
_REASONING_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "redacted_reasoning_content",
        "thinking",
        "thinking_blocks",
        "reasoning_blocks",
    }
)
#: 嵌套在 extensions 下的 provider 命名空间里可能出现的思考字段
_NESTED_REASONING_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "redacted_reasoning_content",
        "thinking",
        "thinking_blocks",
        "reasoning_blocks",
    }
)
#: 列表型 content 里属于思考内容的块类型
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "redacted_thinking"})


def normalize_context_window(value: Any) -> int:
    """把模型上下文窗口归一成正整数；0 / 非法值表示未知。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        number = int(value)
        return number if number > 0 else 0
    if isinstance(value, str):
        text = value.strip().replace("_", "").replace(",", "")
        if text:
            try:
                number = int(float(text))
            except ValueError:
                return 0
            return number if number > 0 else 0
    return 0


def resolve_context_window(provider: Any) -> int:
    """从当前 provider / 注册模型解析模型提供的上下文窗口大小。"""
    if provider is None:
        return 0
    for attr in ("context_window", "model_context_window", "context_limit"):
        window = normalize_context_window(getattr(provider, attr, None))
        if window > 0:
            return window
    # 兼容只挂了 registered_key、没把 context_window 拷到 provider 的旧装配。
    registered_key = str(getattr(provider, "registered_key", "") or "")
    if registered_key:
        try:
            from neobot_chat import get_model_registry

            model = get_model_registry().get(registered_key)
            return normalize_context_window(getattr(model, "context_window", None))
        except Exception:  # noqa: BLE001 - 未注册/测试替身都按未知处理
            return 0
    return 0


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算消息列表的 token 数（与既有口径一致：字符数 / 0.75）。"""
    total_chars = 0
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        try:
            non_content = str(
                {key: value for key, value in message.items() if key != "content"}
            )
        except Exception:  # noqa: BLE001 - 畸形消息不拖垮阈值判定
            non_content = ""
        total_chars += len(non_content) + visible_content_length(message.get("content"))
    return int(total_chars / 0.75)


def context_usage_ratio(tokens: int, context_window: int) -> float:
    """当前估算 token 数占模型上下文窗口的比例；窗口未知返回 0.0。"""
    window = normalize_context_window(context_window)
    if window <= 0:
        return 0.0
    try:
        used = max(0, int(tokens))
    except (TypeError, ValueError):
        used = 0
    return used / float(window)


def should_auto_summarize(tokens: int, context_window: int) -> bool:
    """是否达到 80% 自动总结阈值。"""
    return context_usage_ratio(tokens, context_window) >= CONTEXT_SUMMARY_TRIGGER_RATIO


def should_drop_reasoning(tokens: int, context_window: int) -> bool:
    """自动总结后是否仍大于 60%（触发丢弃 reasoning / 完整总结）。"""
    return context_usage_ratio(tokens, context_window) > CONTEXT_REASONING_DROP_RATIO


def strip_reasoning_blocks(messages: list[dict[str, Any]]) -> int:
    """就地移除消息里的全部 reasoning block，返回移除的字段/块数量。

    覆盖三种形态：顶层 ``reasoning_content`` 等字段、``extensions`` 里的
    ``reasoning``/provider thinking blocks，以及列表型 content 中的 thinking 块。
    """
    removed = 0
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        for key in list(message.keys()):
            if key in _REASONING_KEYS:
                message.pop(key, None)
                removed += 1
        extensions = message.get("extensions")
        if isinstance(extensions, dict):
            for key in list(extensions.keys()):
                value = extensions[key]
                if key in _NESTED_REASONING_KEYS:
                    extensions.pop(key, None)
                    removed += 1
                    continue
                if isinstance(value, dict):
                    for sub_key in list(value.keys()):
                        if sub_key in _NESTED_REASONING_KEYS:
                            value.pop(sub_key, None)
                            removed += 1
                    if not value:
                        extensions.pop(key, None)
            if not extensions:
                message.pop("extensions", None)
        content = message.get("content")
        if isinstance(content, list):
            kept = [
                block
                for block in content
                if not (
                    isinstance(block, dict)
                    and str(block.get("type") or "").strip().lower()
                    in _REASONING_BLOCK_TYPES
                )
            ]
            removed += len(content) - len(kept)
            if len(kept) != len(content):
                message["content"] = kept
    return removed


def strip_reasoning_from_queue(queue: Any, queue_key: str) -> int:
    """清掉队列窗口 / 淘汰缓冲里附在工具调用上的思考内容，返回清理条数。"""
    if queue is None or not str(queue_key or ""):
        return 0
    removed = 0
    seen: set[int] = set()
    for getter_name in ("entries", "pending_evicted_entries"):
        getter = getattr(queue, getter_name, None)
        if not callable(getter):
            continue
        try:
            entries = getter(queue_key) or ()
        except Exception:  # noqa: BLE001 - 队列替身/清理失败不影响回复
            continue
        for entry in entries:
            tool_call = getattr(entry, "tool_call", None)
            if tool_call is None or id(tool_call) in seen:
                continue
            seen.add(id(tool_call))
            if str(getattr(tool_call, "reasoning", "") or "").strip():
                try:
                    tool_call.reasoning = ""
                except Exception:  # noqa: BLE001 - frozen dataclass 替身跳过
                    continue
                removed += 1
    return removed
