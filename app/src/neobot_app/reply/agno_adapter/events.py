"""Agno 驱动层的共享数据类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class AgnoTurnTimeout(Exception):
    """Agno 循环超时（静默预算耗尽或单轮模型超时）。

    ``phase`` 区分超时发生在哪一段：``model``（模型调用）或 ``tool``（工具执行），
    编排器据此决定是走沉默取消还是普通超时收尾。
    """

    def __init__(self, phase: str, detail: str = "") -> None:
        super().__init__(detail or f"agno {phase} timeout")
        self.phase = phase
        self.detail = detail


@dataclass
class AgnoTurnResult:
    """一轮 Agno 循环的产出。

    编排器只依赖这几个字段：消息列表要回填给后续轮次，工具体验要记日志/调试，
    图片与用量要交给原生视觉与计费链路，取消标记决定外层循环是否终止。
    """

    #: Agno 原生消息（转回编排器 dict 之前）：历史 + 本轮输入 + 本轮产出
    messages: list[Any] = field(default_factory=list)
    #: 本轮下发给 Agno 的那几条（与 messages 里的同一个对象）：用于把「输入」和「产出」分开
    sent_messages: list[Any] = field(default_factory=list)
    #: 本轮内执行的工具名（按执行顺序，含失败）
    tool_names: list[str] = field(default_factory=list)
    #: 本轮内工具失败次数
    tool_failures: int = 0
    #: 图像解析工具产出的图片附件（原生视觉用）
    image_parts: list[dict] = field(default_factory=list)
    #: 用量扩展（最后一次模型调用的 usage，供计费与调试）
    usage: dict[str, Any] | None = None
    #: 结束原因（最后一次模型调用的 finish_reason）
    finish_reason: str | None = None
    #: 本轮被工具 cancel 主动终止
    cancelled: bool = False
    #: 第二轮及之后的模型调用次数（用于调试与上限判断）
    model_calls: int = 0
    raw_response: dict[str, Any] = field(default_factory=dict)
