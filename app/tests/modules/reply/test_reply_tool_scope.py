"""reply_tool_scope：工具调用期间生效，返回后对后台任务也失效。"""

from __future__ import annotations

import asyncio

from neobot_app.agent_tools.invocation import CURRENT_REPLY_TOOL, reply_tool_scope


async def test_scope_active_inside_and_reset_after() -> None:
    class Tool:
        @reply_tool_scope
        async def run(self):
            scope = CURRENT_REPLY_TOOL.get()
            assert scope is not None and scope.active is True
            return scope

    tool = Tool()
    scope = await tool.run()

    assert scope.active is False
    assert CURRENT_REPLY_TOOL.get() is None


async def test_background_task_inherits_scope_but_sees_inactive_after_return() -> None:
    seen: dict[str, bool] = {}

    class Tool:
        @reply_tool_scope
        async def run(self):
            async def later() -> None:
                await asyncio.sleep(0)
                scope = CURRENT_REPLY_TOOL.get()
                seen["active"] = bool(scope is not None and scope.active)

            self.task = asyncio.create_task(later())

    tool = Tool()
    await tool.run()
    await tool.task

    assert seen["active"] is False
