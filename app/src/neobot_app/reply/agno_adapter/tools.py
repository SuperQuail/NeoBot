"""把编排器本轮的回复工具包桥接成 Agno 工具。

Agno 执行工具时会先做参数校验再调 entrypoint，所以这里不重新生成 schema（那会和
``ReplyToolExecutor.definitions()`` 重复维护两份，迟早漂移），而是：

- 用编排器产出的 ``ToolDefinition`` 填 ``Function.parameters``，并打开
  ``skip_entrypoint_processing``，让 Agno 直接采用这份 schema；
- entrypoint 统一是 ``**kwargs`` 函数，把参数原样交给现有执行器
  ``ReplyToolExecutor.execute``；by-name 分发的语义因此完全不变。

工具通过一个 Agno ``Toolkit`` 暴露：裸 Function 会被 Agno 在 run 开始时快照成不可
替换的列表，而 Toolkit 每批工具调用前都会重新收集成员——技能按需加载（
``skills__load_tools``）与跨聊天预激活因此能在同一个 run 里拿到新工具。

工具权限、官方通道能力过滤、技能白名单都会在 ``execute`` 内部照旧生效，这里不做
二次拦截，也不做任何缓存/重试，避免同一次调用被执行两次。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Any

from agno.agent import Agent
from agno.tools.function import Function
from agno.tools.toolkit import Toolkit

#: FunctionCall 按**参数名**注入框架对象（agent/team/run_context/fc/images/...）。
#: 业务工具没有任何一个是给框架用的，显式跳过即可，避免模型传了同名字段被静默覆盖。
_SKIP_INJECTED_PARAMS = frozenset(
    {"agent", "team", "run_context", "fc", "_agno_agent", "_agno_team", "_agno_run_context"}
    | {"images", "videos", "audios", "files"}
)

#: 编排器的工具名里可能出现 ``agent_tools__run_code`` 这类双下划线组合；Agno 不用它
#: 做分组，但 OpenAPI 兼容后端对名字只要求 a-z A-Z 0-9 _ -，因此不做任何改写。
_EMPTY_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}, "required": []}


class AgnoToolBridge:
    """持有一次回复的工具执行器，并把每个工具暴露成 Agno Toolkit 成员。"""

    def __init__(
        self,
        executor: Any,
        *,
        definitions: list[dict] | None = None,
        excluded: frozenset[str] | None = None,
    ) -> None:
        self._executor = executor
        self._excluded = excluded or frozenset()
        self._raw_definitions = list(definitions) if definitions is not None else list(executor.definitions())
        #: 本轮已执行过的工具名（含失败），供编排器日志/调试使用
        self.called_tools: list[str] = []
        #: 正在执行的那条 tool_call 的 id（Agno 一次只执行一条，编排器据此写好历史）
        self.current_call_id: str = ""
        self.execution_lock = asyncio.Lock()
        #: 每次按需加载后 +1，编排器据此判断工具表是否变化
        self.revision = 0
        self._functions: list[Function] = self._build_functions()

    # ------------------------------------------------------------------
    # 定义 → Function
    # ------------------------------------------------------------------
    def _build_functions(self) -> list[Function]:
        functions: list[Function] = []
        seen: set[str] = set()
        for definition in self._raw_definitions:
            function = definition.get("function") if isinstance(definition, dict) else None
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "")
            if not name or name in seen or name in self._excluded:
                continue
            seen.add(name)
            description = function.get("description")
            parameters = function.get("parameters")
            functions.append(
                Function(
                    name=name,
                    description=str(description) if description else None,
                    parameters=parameters if isinstance(parameters, dict) else dict(_EMPTY_PARAMETERS),
                    entrypoint=self._make_entrypoint(name),
                    # schema 以编排器为准，不让 Agno 再内省 **kwargs 重新生成
                    skip_entrypoint_processing=True,
                    # 一批工具执行完就交还编排器：下一轮要注入新消息/图片/静默提醒
                    stop_after_tool_call=True,
                )
            )
        return functions

    def _make_entrypoint(self, name: str) -> Callable[..., Any]:
        bridge = self

        async def _call(**kwargs: Any) -> Any:
            return await bridge.invoke(name, kwargs)

        _call.__name__ = name
        return _call

    def bind_call_id(self, tool_call_id: str) -> None:
        """由编排器在**执行前**写入当前 tool_call id。"""
        self.current_call_id = str(tool_call_id or "")

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    async def invoke(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """执行一次工具调用；返回执行器的原始结果，异常原样上抛。

        异常交给 Agno 的 ``function_call_error`` 处理，与旧循环一样会把失败原因回填给
        模型，但不会重复执行。
        """
        self.called_tools.append(name)
        return await self._executor.execute(name, dict(arguments))

    def functions(self) -> list[Function]:
        return list(self._functions)

    def definitions(self) -> list[dict]:
        return list(self._raw_definitions)

    # ------------------------------------------------------------------
    # 技能按需加载
    # ------------------------------------------------------------------
    def refresh(self) -> bool:
        """工具集在本轮被改写（技能按需加载 / 跨聊天预激活）后重建工具表。

        返回是否发生了变化。只在**两次模型调用之间**调用，绝不在一批工具调用执行中途
        重建，避免同一批调用的执行路径前后不一致。
        """
        executor = self._executor
        dirty = getattr(executor, "consume_tools_dirty", None)
        changed = bool(dirty()) if callable(dirty) else False
        current = list(executor.definitions())
        if not changed and current == self._raw_definitions:
            return False
        self._raw_definitions = current
        self._functions = self._build_functions()
        self.revision += 1
        return True

    # ------------------------------------------------------------------
    # Agno Toolkit
    # ------------------------------------------------------------------
    def toolkit(self, name: str = "neobot_reply_tools") -> Toolkit:
        """把当前工具注册进一个新的 Agno Toolkit。

        Toolkit 是 Agno 的「运行期可换工具」容器：每批工具调用前它都会重新收集成员，
        因此 ``skills__load_tools`` 刚激活的技能工具在同一个 run 的下一轮就可用。
        """
        toolkit = Toolkit(name=name, auto_register=False)
        self.sync_toolkit(toolkit)
        return toolkit

    def sync_toolkit(self, toolkit: Toolkit) -> None:
        """按当前定义同步 Toolkit 成员（只增删差集，已存在的 Function 不重建）。"""
        current = {function.name: function for function in self._functions}
        registered = toolkit.get_functions()
        for name in [existing for existing in registered if existing not in current]:
            registered.pop(name, None)
        for name, function in current.items():
            if name in registered:
                continue
            registered[name] = Function(
                name=name,
                description=function.description,
                parameters=function.parameters,
                entrypoint=self._make_entrypoint(name),
                skip_entrypoint_processing=True,
                stop_after_tool_call=True,
            )


def build_agno_agent(
    *,
    model: Any,
    tools: list[Any],
    max_tool_turns: int,
    agent_id: str = "neobot-reply-agent",
    name: str = "NeoBot",
) -> Agent:
    """构造一个只用工具循环、不带任何额外上下文的 Agno Agent。

    所有提示词/记忆/历史都由编排器自己管理，因此这里把所有「Agno 附加物」显式关掉：
    不加历史、不加记忆、不注入日期、不 markdown 化、不存媒体、不写数据库、不发遥测。
    ``tool_call_limit`` 取编排器的单轮工具轮数上限，让 Agno 在超限后停批收尾，
    与旧循环的 ``max_iterations`` 语义对齐。
    """
    from os import environ

    # 兜底：即使调用方忘了设置，也不让本次 Agent 打开上报
    environ["AGNO_TELEMETRY"] = "false"
    return Agent(
        id=agent_id,
        name=name,
        model=model,
        tools=list(tools),
        telemetry=False,
        debug_mode=False,
        # 上下文完全由编排器提供
        add_history_to_context=False,
        enable_agentic_memory=False,
        update_memory_on_run=False,
        add_datetime_to_context=False,
        add_name_to_context=False,
        add_location_to_context=False,
        markdown=False,
        use_json_mode=False,
        parse_response=False,
        # NeoBot 自己落库；Agno 不建 session、不存媒体、不落事件
        db=None,
        store_media=False,
        store_events=False,
        store_history_messages=False,
        store_tool_messages=False,
        send_media_to_model=False,
        # 轮次由 stop_after_tool_call 控制（每批工具后交还编排器）；
        # 这里只防单批工具调用异常膨胀。
        tool_call_limit=64,
    )
