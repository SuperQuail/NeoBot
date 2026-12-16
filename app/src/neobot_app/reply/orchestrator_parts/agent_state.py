"""agent 循环内跨工具回调共享的可变状态。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from neobot_app.time_context import epoch_seconds


@dataclass
class AgentLoopState:
    """一次 agent 回复管线中，工具回调与主循环共同维护的可变字段。"""

    reply_sent: bool = False
    cancelled: bool = False
    is_group: bool = False
    rendered_user_ids: set[str] = field(default_factory=set)
    previous_entries: list[Any] = field(default_factory=list)

    # ── 用户档案/好感度周期 diff（默认每 2 小时） ──
    user_profile_snapshot: dict[str, dict[str, Any]] = field(default_factory=dict)
    user_profile_diff_checked_at: float | None = None

    # ── 时间上下文（DSH time-context 语义） ──
    #: 管线内的回合序号（每次挂起恢复 / 新消息 +1），渲染进 ``turn {n}``。
    time_context_turn: int = 0
    #: 最后一条**模型可见**消息的时间（epoch 秒）：队列 occurred_at 优先，
    #: 取不到时用当前时间。首次（step 1）注入的经过时长以它为基线。
    time_context_last_message_at: float | None = None
    #: 上一次 durable 时间上下文的注入时间（epoch 秒）：刷新节流只看它，
    #: 不看 last_message_at（消息频繁但时间上下文不该频繁注入）。
    time_context_injected_at: float | None = None
    #: 本回合内上一次注入的时间（epoch 秒）：同一回合后续 step 的经过时长基线，
    #: 每回合开始时清空（对应 DSH 的 ``lastTurnInjectionTime``）。
    time_context_turn_injected_at: float | None = None

    def note_model_visible_message(self, occurred_at: int | float | None = None) -> None:
        """记录一条模型可见消息的时间（有 occurred_at 用它，否则用当前时间）。"""
        self.time_context_last_message_at = (
            float(occurred_at) if occurred_at is not None else epoch_seconds()
        )

    def note_model_visible_entries(self, entries: Iterable[Any] | None) -> None:
        """按队列条目批量推进模型可见消息时间。

        取条目里最大的 ``occurred_at``；条目都没有时间信息时退回当前时间；
        空列表不改变基线（没有新的模型可见消息）。
        """
        items = list(entries or ())
        if not items:
            return
        stamps = [
            float(entry.occurred_at)
            for entry in items
            if getattr(entry, "occurred_at", None) is not None
        ]
        self.note_model_visible_message(max(stamps) if stamps else None)
