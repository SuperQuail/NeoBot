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
import base64
from collections.abc import Callable, Mapping
from typing import Any

from agno.agent import Agent
from agno.media import Image
from agno.tools.function import Function, FunctionExecutionResult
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

#: 有真实外部副作用的发送类工具：执行后禁止自动重试模型请求。
SEND_TOOL_NAMES = frozenset(
    {
        "send_reply",
        "send_long_reply",
        "send_official_markdown",
        "speak",
        "poke_user",
        "react_emoji",
    }
)

#: ``data:<mime>;base64,<payload>`` 的最小解析：编排器内联的图片都是这个形态。
_DATA_URL_PREFIX = "data:"


def tool_result_parts(result: Any) -> list[dict]:
    """工具结果携带的图片块（``ImageContextResult.image_parts``），没有就是空列表。"""
    if result is None:
        return []
    parts = getattr(result, "image_parts", None)
    return list(parts) if parts else []


def agno_images_from_parts(parts: list[dict]) -> list[Image]:
    """编排器的 ``image_url`` 图片块 → Agno ``Image``。

    data URL 直接解成 bytes（base64 字符串本身永远是合法 URL 形态，Agno 的
    ``filepath`` 分支会把它当成路径读失败）；http(s) URL 原样交给后端拉取。
    解析不出内容的块跳过：宁可少一张图，也不要让工具结果整体变成异常。
    """
    images: list[Image] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        payload = part.get("image_url")
        url = payload.get("url") if isinstance(payload, dict) else None
        if not isinstance(url, str) or not url:
            continue
        detail = payload.get("detail") if isinstance(payload, dict) else None
        image: Image | None = None
        if url.startswith(_DATA_URL_PREFIX):
            header, _, encoded = url.partition(",")
            if not encoded:
                continue
            mime = header[len(_DATA_URL_PREFIX):].partition(";")[0] or None
            try:
                image = Image(content=base64.b64decode(encoded, validate=False), mime_type=mime)
            except ValueError:
                image = None
        elif url.startswith(("http://", "https://")):
            image = Image(url=url)
        if image is None:
            continue
        if isinstance(detail, str) and detail:
            image.detail = detail
        images.append(image)
    return images


class AgnoToolBridge:
    """持有一次回复的工具执行器，并把每个工具暴露成 Agno Toolkit 成员。"""

    def __init__(
        self,
        executor: Any,
        *,
        definitions: list[dict] | None = None,
        excluded: frozenset[str] | None = None,
        approval_required: frozenset[str] | None = None,
        approval_resolver: Any = None,
    ) -> None:
        self._executor = executor
        #: 需要人工确认的工具名：Agno 会让 run 停在 requires_confirmation。
        self._approval_required = approval_required or frozenset()
        #: 消费 RunRequirement 的宿主回调：async (name, args) -> (bool, reason)
        self.approval_resolver = approval_resolver
        #: 必须穿透 Agno 的致命异常（语音拦截等）：不能被当成普通工具失败回填。
        self.fatal_error: BaseException | None = None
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

    @property
    def sent_any(self) -> bool:
        """本轮是否已经有过真实发送（发送后不再自动重试模型请求）。"""
        return any(name in SEND_TOOL_NAMES for name in self.called_tools)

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
                    requires_confirmation=name in self._approval_required,
                )
            )
        return functions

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
        from neobot_contracts.ports.speaking import SpeechBlocked

        self.called_tools.append(name)
        try:
            return await self._executor.execute(name, dict(arguments))
        except SpeechBlocked as exc:
            self.fatal_error = exc
            raise

    def _make_entrypoint(self, name: str) -> Callable[..., Any]:
        bridge = self

        async def _call(**kwargs: Any) -> Any:
            result = await bridge.invoke(name, kwargs)
            parts = tool_result_parts(result)
            if not parts:
                # 普通文本结果原样返回：Agno 会自己把它包成 success。
                return result
            images = agno_images_from_parts(parts)
            # 图片本体走 Agno 的媒体通道：models/base.py 在工具结果的 images 非空时
            # 追加一条带图的 user 消息，紧接着的下一次模型调用就能真正看到它。
            return FunctionExecutionResult(
                status="success",
                result=str(result),
                images=images or None,
            )

        _call.__name__ = name
        return _call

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
                requires_confirmation=name in self._approval_required,
            )


def build_agno_agent(
    *,
    model: Any,
    tools: list[Any],
    max_tool_turns: int,
    agent_id: str = "neobot-reply-agent",
    name: str = "NeoBot",
    db: Any = None,
    system_prompt: str | None = None,
    history_messages: int | None = None,
) -> Agent:
    """构造一个只用工具循环的 Agno Agent。

    **历史归属**（P0-3 的契约，见 ``session.py`` 顶部）：对话历史归 Agno 的 session。
    拿到 ``db`` 时打开 ``add_history_to_context``，Agno 会把同一 ``session_id`` 上
    之前 run 的消息当成上下文回放，编排器因此每轮只喂增量；没有 ``db``（会话持久化
    被关闭，或测试里不接数据库）时 Agno 不持有任何历史，调用方必须自己每轮全量注入。

    其余「Agno 附加物」仍全部关掉：不加记忆、不注入日期/名字/位置、不 markdown 化、
    不存媒体、不落事件、不发遥测。``system_prompt`` 通过 ``agent.system_message`` 传入
    且 ``add_to_agent_memory=False``——每轮都下发，但不写进会话历史（提示词每轮都在变，
    落进历史只会重复占上下文）。

    ``store_history_messages=True`` 是既定决策：每次 run 落库它自己的消息**加上**本轮
    回放的历史（存储量随会话长度二次增长），换来的是「run 的 messages 就是这一轮模型
    实际看到的完整上下文」，便于调试与审计。回放本身不受影响（历史消息带
    ``from_history`` 标记，``get_messages`` 默认跳过）。
    """
    from os import environ

    from agno.models.message import Message as AgnoMessage

    from .session import history_messages_limit

    # 兜底：即使调用方忘了设置，也不让本次 Agent 打开上报
    environ["AGNO_TELEMETRY"] = "false"
    session_enabled = db is not None
    agent = Agent(
        id=agent_id,
        name=name,
        model=model,
        tools=list(tools),
        telemetry=False,
        debug_mode=False,
        # 历史由 Agno session 承载（有 db 才成立），其余上下文仍由编排器提供
        add_history_to_context=session_enabled,
        # Agno 默认只回放最近 3 次 run，而这里一次 run 只跑一轮模型调用，必须放宽。
        num_history_messages=history_messages if history_messages is not None else history_messages_limit(),
        enable_agentic_memory=False,
        update_memory_on_run=False,
        add_datetime_to_context=False,
        add_name_to_context=False,
        add_location_to_context=False,
        markdown=False,
        use_json_mode=False,
        parse_response=False,
        db=db,
        store_media=False,
        store_events=False,
        # 会话持久化：session 里的消息就是历史真相源（见模块文档）
        store_history_messages=session_enabled,
        store_tool_messages=session_enabled,
        send_media_to_model=False,
        # 轮次由 stop_after_tool_call 控制（每批工具后交还编排器）；
        # 这里只防单批工具调用异常膨胀。
        tool_call_limit=64,
    )
    if system_prompt is not None:
        # add_to_agent_memory=False：每轮下发，但不落进会话历史（提示词每轮都变）
        agent.system_message = AgnoMessage(
            role="system", content=system_prompt, add_to_agent_memory=False
        )
    return agent


def agent_history_policy(agent: Any) -> dict[str, Any]:
    """把「历史归属」契约暴露成可断言的字段（测试/诊断共用）。

    契约内容：拿得到 db 时，Agno session 持有历史（``add_history_to_context`` 打开、
    历史与工具消息都落库）；没有 db 时四项全关，历史退回由编排器每轮全量注入。
    """
    return {
        "db": getattr(agent, "db", None),
        "add_history_to_context": bool(getattr(agent, "add_history_to_context", False)),
        "store_history_messages": bool(getattr(agent, "store_history_messages", False)),
        "store_tool_messages": bool(getattr(agent, "store_tool_messages", False)),
        "num_history_messages": getattr(agent, "num_history_messages", None),
        "num_history_runs": getattr(agent, "num_history_runs", None),
    }
