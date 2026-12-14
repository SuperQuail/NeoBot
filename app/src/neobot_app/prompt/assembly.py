"""一次请求的初始消息装配：system 前缀 → 聊天记录 → 尾部上下文。

**只追加**约定
--------------
现代 harness 的上下文缓存（provider 前缀缓存 / Agno session 水位线）都按
「消息序列的前缀」命中。因此本模块是**唯一**决定前缀顺序的地方，并且只做追加：

    1. system            每个会话（或管线重建点）内逐字节稳定；
    2. 聊天记录           同一会话跨轮只增不改（历史行文本必须稳定）;
    3. 尾部上下文         群档案 / 群友信息 / 印象 / 技能索引 / 允许工具 / @ 提示…
                         每轮都可能变，但都落在历史**之后**，不污染前缀。

调用方只允许在这三条之后继续追加（后台通知 / 提醒 / 时间块），并且只能在
**管线重建**时重新调用本函数取一份新的快照 —— 也就是说尾部上下文的刷新点
就是管线重建点，而不是每一次模型调用。

管线重建点（各自的调用方负责）：
- 新事件（agent 模式）：``orchestrator_parts/agent_prompt.py::_prepare_agent_messages``；
- 新事件（普通模式）：``orchestrator_parts/modes.py::_run_common_mode``；
- 私聊历史压缩：``orchestrator_parts/generate.py::_compact_private_history``
  （历史被检查点替换后，旧的头部已经不在了；下一次模型调用以新历史为前缀）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any


def assemble_initial_messages(
    *,
    system: str,
    history: Sequence[dict[str, Any]] | None = None,
    tail_context: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """按「system → 聊天记录 → 尾部上下文」装配初始消息列表。

    ``history`` 是历史行（user / assistant / tool 消息），``tail_context`` 是本轮
    的尾部上下文与动态块（群档案 / 印象 / 技能索引 / @ 提示…）。两者都不复制、
    不重排：历史原样成为前缀，尾部原样追加在后面。
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    if tail_context:
        messages.extend(tail_context)
    return messages
