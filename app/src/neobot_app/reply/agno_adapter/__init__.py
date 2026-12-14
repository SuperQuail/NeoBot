"""Agno 驱动层：把稳定版 Agno 的 Agent 循环接到现有 provider / 工具执行器上。

对外只暴露三个稳定入口：

- :class:`AgnoNeoBotModel` —— 把 ``neobot_chat`` 的 ``Provider`` 包成 Agno ``Model``；
- :class:`AgnoToolBridge` —— 把编排器本轮的回复工具包接到 Agno 的 ``Function`` 上；
- :func:`run_agno_turn` —— 跑一轮「模型 + 工具」循环并回填编排器消息列表。

会话历史归 Agno 的 session（见 ``session.py``）：:func:`get_session_store` 给出进程级
会话库，:func:`session_id_for` 把队列键映射成稳定的 ``session_id``。

其余模块都是这些入口的内部实现，编排器不应直接依赖。
"""

from __future__ import annotations

from .events import AgnoTurnResult, AgnoTurnTimeout
from .model import AgnoNeoBotModel, disable_agno_telemetry
from .session import (
    AgnoSessionStore,
    configure_session_store,
    get_session_store,
    history_messages_limit,
    reset_session_store,
    session_id_for,
)
from .tools import AgnoToolBridge, agent_history_policy, build_agno_agent
from .turn import run_agno_turn

__all__ = [
    "AgnoNeoBotModel",
    "AgnoSessionStore",
    "AgnoToolBridge",
    "AgnoTurnResult",
    "AgnoTurnTimeout",
    "agent_history_policy",
    "build_agno_agent",
    "configure_session_store",
    "disable_agno_telemetry",
    "get_session_store",
    "history_messages_limit",
    "reset_session_store",
    "run_agno_turn",
    "session_id_for",
]
