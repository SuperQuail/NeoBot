"""审批与发送禁重试的接线点：Agno Function 标记 + 工具桥发送记录。"""

from __future__ import annotations

import pytest

from neobot_app.reply.agno_adapter.tools import AgnoToolBridge, SEND_TOOL_NAMES


def _definition(name: str) -> dict:
    return {
        "type": "function",
        "function": {"name": name, "description": name, "parameters": {"type": "object"}},
    }


class _Executor:
    def __init__(self, names: list[str], *, approval: set[str] | None = None) -> None:
        self._names = names
        self._approval = approval or set()
        self.executed: list[str] = []

    def definitions(self) -> list[dict]:
        return [_definition(name) for name in self._names]

    def approval_required_tools(self) -> set[str]:
        return set(self._approval)

    async def execute(self, name: str, args: dict) -> str:
        self.executed.append(name)
        return f"{name} ok"


def test_executor_declared_tools_require_confirmation() -> None:
    bridge = AgnoToolBridge(
        _Executor(["send_reply", "web_search"], approval={"send_reply"}),
        approval_required=frozenset({"send_reply"}),
    )
    flags = {function.name: function.requires_confirmation for function in bridge.functions()}
    assert flags == {"send_reply": True, "web_search": False}


def test_sent_any_tracks_send_tools_only() -> None:
    bridge = AgnoToolBridge(_Executor(["send_reply", "web_search"]))
    assert bridge.sent_any is False
    bridge.called_tools.append("web_search")
    assert bridge.sent_any is False
    bridge.called_tools.append("send_reply")
    assert bridge.sent_any is True
    assert SEND_TOOL_NAMES >= {"send_reply", "speak", "send_long_reply"}


@pytest.mark.asyncio
async def test_invoke_records_send_tool() -> None:
    bridge = AgnoToolBridge(_Executor(["send_reply"]))
    await bridge.invoke("send_reply", {"text": "hi"})
    assert bridge.sent_any is True
