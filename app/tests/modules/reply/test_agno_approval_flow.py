"""审批迁移：Agno 暂停 -> 宿主回调 -> continue_run 续跑（每轮一次模型调用）。"""

from __future__ import annotations

import json

from neobot_app.reply.agno_adapter.tools import AgnoToolBridge
from neobot_app.reply.agno_adapter.turn import run_agno_turn


class _Provider:
    model = "approval-test"
    registered_key = ""

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    async def chat(self, messages, tools=None):
        self.calls.append(list(messages))
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-risky",
                    "type": "function",
                    "function": {"name": "risky_tool", "arguments": "{}"},
                }
            ],
        }


class _Executor:
    def __init__(self, *, approve: bool) -> None:
        self.approve = approve
        self.executed: list[str] = []
        self.asked: list[str] = []

    def definitions(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "risky_tool",
                    "description": "needs approval",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def approval_required_tools(self) -> set[str]:
        return {"risky_tool"}

    async def resolve_tool_approval(self, name: str, args: dict):
        self.asked.append(name)
        return (True, "") if self.approve else (False, "管理员拒绝了这次操作")

    async def execute(self, name: str, args: dict):
        self.executed.append(name)
        return "executed"


def _bridge(executor: _Executor) -> AgnoToolBridge:
    return AgnoToolBridge(
        executor,
        approval_required=frozenset({"risky_tool"}),
        approval_resolver=executor.resolve_tool_approval,
    )


def _tool_contents(result) -> str:
    return json.dumps(
        [
            str(getattr(message, "content", ""))
            for message in result.messages
            if getattr(message, "role", "") == "tool"
        ],
        ensure_ascii=False,
    )


async def test_approved_requirement_runs_tool_once():
    executor = _Executor(approve=True)
    result = await run_agno_turn(
        provider=_Provider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=_bridge(executor),
        max_tool_turns=1,
    )

    assert executor.asked == ["risky_tool"]
    assert executor.executed == ["risky_tool"]
    assert "executed" in _tool_contents(result)


async def test_rejected_requirement_never_executes_tool():
    executor = _Executor(approve=False)
    result = await run_agno_turn(
        provider=_Provider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=_bridge(executor),
        max_tool_turns=1,
    )

    assert executor.asked == ["risky_tool"]
    assert executor.executed == []
    # 拒绝理由进入工具回执，模型据此收尾。
    assert "管理员拒绝了这次操作" in _tool_contents(result)


async def test_tools_without_declaration_skip_approval():
    executor = _Executor(approve=False)
    result = await run_agno_turn(
        provider=_Provider(),
        messages=[{"role": "user", "content": "go"}],
        bridge=AgnoToolBridge(executor),
        max_tool_turns=1,
    )

    assert executor.asked == []
    assert executor.executed == ["risky_tool"]
    assert "executed" in _tool_contents(result)


async def test_speech_blocked_propagates_out_of_agno():
    """语音策略拦截不能被 Agno 当成普通工具失败吞掉。"""
    import pytest
    from neobot_contracts.ports.speaking import SpeechBlocked

    class _Blocking(_Executor):
        async def execute(self, name: str, args: dict):
            raise SpeechBlocked("blocked")

    with pytest.raises(SpeechBlocked):
        await run_agno_turn(
            provider=_Provider(),
            messages=[{"role": "user", "content": "go"}],
            bridge=_bridge(_Blocking(approve=True)),
            max_tool_turns=1,
        )
