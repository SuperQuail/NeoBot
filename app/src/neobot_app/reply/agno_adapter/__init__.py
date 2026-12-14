"""Agno 驱动层：把稳定版 Agno 的 Agent 循环接到现有 provider / 工具执行器上。

对外只暴露三个稳定入口：

- :class:`AgnoNeoBotModel` —— 把 ``neobot_chat`` 的 ``Provider`` 包成 Agno ``Model``；
- :class:`AgnoToolBridge` —— 把编排器本轮的回复工具包接到 Agno 的 ``Function`` 上；
- :func:`run_agno_turn` —— 跑一轮「模型 + 工具」循环并回填编排器消息列表。

其余模块都是这些入口的内部实现，编排器不应直接依赖。
"""

from __future__ import annotations

from .events import AgnoTurnResult, AgnoTurnTimeout
from .model import AgnoNeoBotModel, disable_agno_telemetry
from .tools import AgnoToolBridge, build_agno_agent
from .turn import run_agno_turn

__all__ = [
    "AgnoNeoBotModel",
    "AgnoToolBridge",
    "AgnoTurnResult",
    "AgnoTurnTimeout",
    "build_agno_agent",
    "disable_agno_telemetry",
    "run_agno_turn",
]
