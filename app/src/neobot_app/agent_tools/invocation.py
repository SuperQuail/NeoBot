"""Host-only bridge between existing skill routing and the shared tool runtime."""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .contracts import ToolContext


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    context: ToolContext
    dispatch: Callable[[str, dict], Awaitable[Any]] | None = None
    definitions: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)


CURRENT_INVOCATION: ContextVar[ToolInvocation | None] = ContextVar("agent_tool_invocation", default=None)
CURRENT_HUMAN_MESSAGE: ContextVar[bool] = ContextVar("agent_tools_human_message", default=False)


@dataclass
class ReplyToolScope:
    """一次模型工具调用期间的作用域。

    ``active`` 在工具返回后置 False：工具里创建的**后台任务**会继承同一个
    作用域对象，但它们执行时工具早已返回，不应再被当成「工具调用内部发送」。
    """

    active: bool = True


CURRENT_REPLY_TOOL: ContextVar[ReplyToolScope | None] = ContextVar(
    "current_reply_tool", default=None
)


def reply_tool_scope(method: Callable) -> Callable:
    """标记主回复管线的工具执行入口：期间插件自动记录让位给 tool result。"""

    @wraps(method)
    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        scope = ReplyToolScope()
        token = CURRENT_REPLY_TOOL.set(scope)
        try:
            return await method(self, *args, **kwargs)
        finally:
            scope.active = False
            CURRENT_REPLY_TOOL.reset(token)

    return wrapped


def human_message_entry(method: Callable) -> Callable:
    """Mark only parsed adapter message entrypoints, never tool arguments or notices."""
    @wraps(method)
    async def wrapped(self: Any, event: dict, *args: Any, **kwargs: Any) -> Any:
        human = (isinstance(event, dict) and event.get("post_type") == "message"
                 and event.get("message_type") in {"group", "private"}
                 and str(event.get("user_id", "")) != str(event.get("self_id", "")))
        marker = CURRENT_HUMAN_MESSAGE.set(human)
        try:
            return await method(self, event, *args, **kwargs)
        finally:
            CURRENT_HUMAN_MESSAGE.reset(marker)
    return wrapped
