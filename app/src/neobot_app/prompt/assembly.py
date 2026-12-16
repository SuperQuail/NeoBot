"""一次请求的初始消息装配：system 前缀 → 聊天记录 → 历史总结 → 尾部上下文。

**只追加**约定
--------------
现代 harness 的上下文缓存（provider 前缀缓存 / Agno session 水位线）都按
「消息序列的前缀」命中。因此本模块是**唯一**决定前缀顺序的地方，并且只做追加：

    1.  system            每个会话（或管线重建点）内逐字节稳定；
    2.  聊天记录           同一会话跨轮只增不改（历史行文本必须稳定）;
    2.5 历史总结          ``<compacted-summary>`` 检查点（可选）：被它覆盖的旧消息
                         不再出现在聊天记录里，由它代表；同一管线内只注入一次；
                         排在聊天记录**之后**、尾部上下文之前（见下）；
    3.  尾部上下文         群档案 / 群友信息 / 印象 / 技能索引 / 允许工具 / @ 提示…
                         每轮都可能变，但都落在历史**之后**，不污染前缀。

历史总结为什么排在聊天记录**之后**
----------------------------------
总结文本在每次滚动压缩后都会换成新的一份 —— 它是**可变**内容，和群档案、技能索引
一样不能落在历史之前。它一旦占住 ``system`` 与聊天记录之间的位置，历史区间就跟着
整段失效：

- provider 的前缀缓存从总结那一行起全部 miss（历史越长浪费越大）；
- Agno session 的顺序匹配（``agno_adapter/session.py::known_prefix_length``）第一条
  就在会话里找不到，``matched = 0`` ⇒ 整段历史被当成新消息重新下发，并在 session 里
  写出第二份重复历史（见「缓存与外发盲区审计」P1-4 的同一条风险链）。

放在历史之后，历史区间逐字节不变，新总结只是追加在尾部的一块背景说明。

调用方只允许在这三条之后继续追加（后台通知 / 提醒 / 时间块），并且只能在
**管线重建**时重新调用本函数取一份新的快照 —— 也就是说尾部上下文的刷新点
就是管线重建点，而不是每一次模型调用。

管线重建点（各自的调用方负责）：
- 新事件（agent 模式）：``orchestrator_parts/agent_prompt.py::_prepare_agent_messages``；
- 新事件（普通模式）：``orchestrator_parts/modes.py::_run_common_mode``；
- 历史总结（history compaction，跨管线滚动）：``agent_prompt.py::_history_compaction_view``
  —— 超过阈值/发生队列淘汰时把最早的 60% 消息与旧总结压成新总结，
  被覆盖的消息不再渲染，未覆盖的照常渲染（见 ``runtime/history_summary.py``）；
- 上下文窗口阈值压缩：``agent_prompt.py::_apply_context_limit``
  —— 达到模型上下文限制的 80% 时压缩较早消息；仍超过 60% 时丢弃 reasoning，
  继续超过则完整总结全部消息（不保留原始上下文）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any


def assemble_initial_messages(
    *,
    system: str,
    history: Sequence[dict[str, Any]] | None = None,
    tail_context: Iterable[dict[str, Any]] | None = None,
    history_summary: str | None = None,
) -> list[dict[str, Any]]:
    """按「system → 聊天记录 → 历史总结 → 尾部上下文」装配初始消息列表。

    ``history`` 是历史行（user / assistant / tool 消息），``tail_context`` 是本轮
    的尾部上下文与动态块（群档案 / 印象 / 技能索引 / @ 提示…）。两者都不复制、
    不重排：历史原样成为前缀，尾部原样追加在后面。

    ``history_summary`` 是该会话持久化的历史总结（见 ``runtime/history_summary.py``）：
    非空时以 ``<compacted-summary>`` 检查点追加在**聊天记录之后**、尾部上下文之前；
    为空的总结不占位（保持默认路径逐字节不变）。

    检查点排在历史之后而不是 system 与聊天记录之间，是为了守住「历史区间只追加」：
    总结每次滚动压缩都会换一份，落在历史之前会让整段历史跟着失效（前缀缓存全 miss、
    Agno session 的顺序匹配失配后重发整段历史）。历史区间因此不受总结有无/换版影响。
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    summary_text = str(history_summary or "").strip()
    if summary_text:
        # 延迟导入：``neobot_app.runtime`` 包在导入期会拉起应用层（→ reply → prompt），
        # 顶层导入会把 prompt 包卷进循环导入。
        from neobot_app.runtime.compact import checkpoint_message

        messages.append(checkpoint_message(summary_text))
    if tail_context:
        messages.extend(tail_context)
    return messages
