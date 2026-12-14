"""把 neobot_chat 的 Provider 包装成 Agno Model。

Agno 的 ``Model`` 是个 dataclass（不是 pydantic 模型），工具循环在
``Model.response`` / ``Model.aresponse`` 里完成。``aresponse`` 内部调用的是
``ainvoke``，所以只要实现 ``ainvoke``，Agno 的**完整工具循环**就是活的，
既不用自己写循环，也不必伪造流式。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

from neobot_chat.reasoning_replay import (
    extract_reasoning,
    provider_label,
    replay_provider_data,
    should_replay,
    with_reasoning,
)
from neobot_chat.schema.types import Message as NeoBotMessage
from neobot_chat.schema.types import ToolCall as NeoBotToolCall
from neobot_chat.schema.types import ToolDefinition as NeoBotToolDefinition

from agno.exceptions import ModelProviderError
from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.message import Message as AgnoMessage
from agno.models.response import ModelResponse


def disable_agno_telemetry() -> None:
    """关掉 Agno 的遥测上报。

    Agno 默认 ``telemetry=True``，每次 run 会向 api.agno.com 发一条 run 事件；环境变量
    ``AGNO_TELEMETRY`` 是它提供的总开关，``!= "true"`` 即关闭。必须在建 Agent 之前设置，
    因为 ``set_telemetry`` 会在每次 run 前重新按环境变量覆盖实例字段。
    """
    from os import environ

    environ["AGNO_TELEMETRY"] = "false"



def content_to_text(content: Any) -> str:
    """把 neobot 消息里的富内容（多模态数组 / 字典）折成纯文本。

    Agno 的 Message.content 支持列表，但原生视觉的图像块由编排器自己拼在消息数组里，
    这里只需要保证文本原样透传；非文本块不应该静默丢失，所以图像块降级成占位符。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
                continue
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            kind = str(item.get("type") or "")
            if kind in {"text", "input_text"}:
                parts.append(str(item.get("text") or ""))
            elif kind in {"image_url", "input_image", "image"}:
                parts.append("[image]")
            else:
                parts.append(str(item))
        return "".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or json.dumps(content, ensure_ascii=False))
    return str(content)


def to_agno_message(message: dict) -> AgnoMessage:
    """编排器 dict 消息 → Agno Message。

    只映射 Agno 认识的字段：``extensions`` 是编排器自己的旁路数据，绝不外传。
    工具调用的 ``arguments`` 保持字符串原样，Agno 会自行 json 解析并做校验。

    历史思考要还原成 Agno 的 ``reasoning_content``（Agno 会把它写进 session，并随
    消息一起回放）：没有会话持久化时编排器每轮全量重发消息，这条路径若不还原，
    思考就会在「关掉 session」的部署里整段丢掉。
    """
    role = str(message.get("role") or "user")
    raw_content = message.get("content")
    # 原生视觉的 image_url 段必须原样交给 provider，压成文本等于让模型看不到图。
    content = raw_content if isinstance(raw_content, list) else content_to_text(raw_content)
    tool_calls = message.get("tool_calls")
    tool_call_id = message.get("tool_call_id")
    extensions = message.get("extensions")
    reasoning, redacted = extract_reasoning(extensions)
    if role == "tool":
        return AgnoMessage(
            role="tool",
            content=content,
            tool_call_id=str(tool_call_id or ""),
            tool_name=(message.get("name") if isinstance(message.get("name"), str) else None),
        )
    if role == "assistant" and tool_calls:
        return AgnoMessage(
            role="assistant", content=content or "", tool_calls=list(tool_calls),
            provider_data=extensions,
            reasoning_content=reasoning,
            redacted_reasoning_content=redacted,
        )
    return AgnoMessage(
        role=role,
        content=content,
        provider_data=extensions,
        reasoning_content=reasoning,
        redacted_reasoning_content=redacted,
    )


def _tool_call_arguments(raw: Any) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        return raw if raw.strip() else "{}"
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


class _TypedArgumentsFunction(dict):
    """``function`` 载荷：既保留 dict 的 JSON 形态，又补上协议要求的 ``type`` 字段。

    ``neobot_chat`` 的 OpenAPI 契约里 ``ToolCall.function`` 只有 ``name`` / ``arguments``，
    但 OpenAI 兼容后端普遍要求 ``function.type == "function"``。这里用 dict 子类让两条
    约束同时成立：业务代码按下标取值，序列化时多一个 ``type``。
    """

    @property
    def type(self) -> str:
        return "function"


@dataclass
class AgnoNeoBotModel(Model):
    """Provider → Agno Model 的适配器。

    - ``ainvoke``：把 Agno 传下来的消息与工具转成 neobot provider 的入参，调用真实
      provider，再把响应统一成 ``ModelResponse``（正文 / 推理 / tool_calls / usage）。
    - ``invoke`` / ``*_stream``：NeoBot 全部走异步管线，同步与流式入口只做「不支持」的
      明确报错，避免 Agno 静默降级到别的路径。
    """

    #: 实际执行请求的 provider（deepseek / openai / anthropic / 本地模拟……）
    provider_adapter: Any = None
    #: 单次模型调用的超时（秒）；None 表示不额外限制
    call_timeout: float | None = None
    response_observer: Any = None
    model_caller: Any = None
    raw_response: Any = None
    raw_request: Any = None
    single_request: bool = False
    tool_bridge: Any = None

    async def arun_function_call(self, function_call):
        # Agno 默认并发调工具；NeoBot 的发送、审核与会话状态不能交错更新。
        if self.tool_bridge is None:
            return await super().arun_function_call(function_call)
        async with self.tool_bridge.execution_lock:
            self.tool_bridge.bind_call_id(function_call.call_id)
            return await super().arun_function_call(function_call)
    #: 最近一次 provider 抛出的原始异常（Agno 可能吞掉，由编排器原样重抛）
    last_error: BaseException | None = None
    #: 本轮是否已经执行过「发送类」工具（send_reply / speak / ...）。
    #: 发过消息后再重试会把同一条回复再发一遍，所以重试门禁依赖这个标记。
    sent_tool_called: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.provider_adapter is not None:
            # 让日志里显示真实后端与注册名，而不是泛泛的 "agno"
            self.provider = f"neobot ({self.id})"

    def get_provider(self) -> str:
        return self.provider or "neobot"

    # ------------------------------------------------------------------
    # 消息 / 工具转换
    # ------------------------------------------------------------------
    def _to_neobot_messages(
        self, messages: list[AgnoMessage], *, has_tools: bool = False
    ) -> list[NeoBotMessage]:
        """Agno 消息（含它自己追加的 assistant/tool 消息）→ neobot provider 入参。

        Agno 会把 system、user、历史 assistant、工具结果按顺序累积在同一条列表里，
        这里逐条直译：provider 本来就吃这套 OpenAI 兼容结构，不需要再拆分。

        **历史的工具调用、工具结果、思考都回放给模型**；思考的**落点**按 provider
        能力声明决定（见 :mod:`neobot_chat.reasoning_replay`）——不认 reasoning 输入字段
        的端点（OpenAI 系）不回放，否则必 400。
        """
        replay_reasoning = should_replay(self.provider_adapter, has_tools=has_tools)
        provider_kind = provider_label(self.provider_adapter)
        result: list[NeoBotMessage] = []
        for message in messages:
            if getattr(message, "temporary", False):
                continue
            role = str(message.role or "user")
            content = message.content if isinstance(message.content, list) else content_to_text(message.content)
            extensions = self._message_extensions(message, replay=replay_reasoning, provider_kind=provider_kind)
            if role == "assistant" and message.tool_calls:
                tool_calls: list[NeoBotToolCall] = []
                for raw_call in message.tool_calls:
                    call = raw_call if isinstance(raw_call, dict) else {}
                    function = call.get("function") or {}
                    name = str(function.get("name") or call.get("name") or "")
                    if not name:
                        continue
                    tool_calls.append(
                        {
                            "id": str(call.get("id") or ""),
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": _tool_call_arguments(function.get("arguments")),
                            },
                        }
                    )
                assistant: NeoBotMessage = {"role": "assistant"}
                assistant["content"] = content or None
                if extensions:
                    assistant["extensions"] = extensions
                if tool_calls:
                    assistant["tool_calls"] = tool_calls
                result.append(assistant)
                continue
            if role == "tool":
                result.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(message.tool_call_id or ""),
                        "content": content,
                    }
                )
                continue
            converted: NeoBotMessage = {"role": role, "content": content}
            if extensions:
                converted["extensions"] = extensions
            result.append(converted)
        return result

    @staticmethod
    def _message_extensions(
        message: AgnoMessage, *, replay: bool, provider_kind: str
    ) -> dict[str, Any] | None:
        """Agno 消息上的旁路数据（provider_data + 需要回放的思考）。

        ``reasoning_content`` 平时只挂在 Agno 消息上（Agno 认为它「不发给 API」）；
        只有能力声明允许回放时才把它写回 ``extensions`` 的中立载体，由 provider 自己
        决定往请求体里放什么、放哪。
        """
        base = message.provider_data if isinstance(message.provider_data, dict) else None
        if not replay:
            return base
        reasoning = getattr(message, "reasoning_content", None)
        redacted = getattr(message, "redacted_reasoning_content", None)
        if not isinstance(reasoning, str) or not reasoning:
            reasoning = None
        if not isinstance(redacted, str) or not redacted:
            redacted = None
        if reasoning is None and redacted is None:
            return base
        return with_reasoning(
            base, text=reasoning, redacted=redacted, provider=provider_kind
        )

    @staticmethod
    def _to_neobot_tools(tools: list[Any] | None) -> list[NeoBotToolDefinition] | None:
        """Agno 工具列表 → provider 的 function 定义。

        内置工具（dict 形态，比如服务端 web_search）原样透传；Agno ``Function``
        取它的 name / description / parameters JSON Schema。
        """
        if not tools:
            return None
        definitions: list[NeoBotToolDefinition] = []
        for tool in tools:
            if isinstance(tool, dict):
                definitions.append(tool)  # type: ignore[arg-type]
                continue
            name = getattr(tool, "name", None)
            if not name:
                continue
            function: dict[str, Any] = {
                "name": str(name),
                "parameters": getattr(tool, "parameters", None)
                or {"type": "object", "properties": {}},
            }
            description = getattr(tool, "description", None)
            if description:
                function["description"] = str(description)
            definitions.append({"type": "function", "function": function})  # type: ignore[typeddict-item]
        return definitions or None

    # ------------------------------------------------------------------
    # 响应转换
    # ------------------------------------------------------------------
    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        """neobot provider 的响应 dict → Agno ModelResponse。

        思考文本按 :func:`neobot_chat.reasoning_replay.extract_reasoning` 的统一键路径取
        （DeepSeek 写在 ``extensions.deepseek.reasoning_content``，Anthropic 写在
        ``extensions.reasoning``/``extensions.anthropic``）；取到就落到 Agno 的
        ``reasoning_content``，Agno 会把它写进 session 并随消息回放。
        """
        data = response if isinstance(response, dict) else {}
        content = data.get("content")
        if content is None:
            text = ""
        elif isinstance(content, str):
            text = content
        else:
            text = json.dumps(content, ensure_ascii=False)
        extensions = data.get("extensions") if isinstance(data.get("extensions"), dict) else {}
        reasoning_content, redacted_reasoning = extract_reasoning(extensions)
        model_response = ModelResponse(
            role="assistant",
            content=text,
            reasoning_content=reasoning_content,
            redacted_reasoning_content=redacted_reasoning,
            # 下一轮必须原样回传的 provider 数据（Anthropic 的签名思考块就靠它随
            # session 走到下一轮）；用量与 finish_reason 不回灌，避免历史膨胀。
            provider_data=replay_provider_data(extensions),
        )
        tool_calls = data.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            model_response.tool_calls = [
                {
                    "id": str(call.get("id") or ""),
                    "type": "function",
                    "function": _TypedArgumentsFunction(
                        {
                            "name": str((call.get("function") or {}).get("name") or ""),
                            "arguments": _tool_call_arguments((call.get("function") or {}).get("arguments")),
                        }
                    ),
                }
                for call in tool_calls
                if isinstance(call, dict)
            ]
        usage = extensions.get("usage")
        if isinstance(usage, dict):
            input_tokens = int(usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            model_response.response_usage = MessageMetrics(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
                or input_tokens + output_tokens,
                reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
                cache_read_tokens=int(usage.get("cache_hit_tokens") or 0),
                cache_write_tokens=int(usage.get("cache_miss_tokens") or 0),
            )
            model_response.input_tokens = input_tokens
            model_response.output_tokens = output_tokens
            model_response.total_tokens = model_response.response_usage.total_tokens
        return model_response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        raise NotImplementedError("AgnoNeoBotModel 不支持流式解析：NeoBot 的流式走 ChatChunk 管线")

    # ------------------------------------------------------------------
    # 真正干活的地方
    # ------------------------------------------------------------------
    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        provider = self.provider_adapter
        if self.tool_bridge is not None:
            # 发送类工具一旦执行，后续模型请求失败不得自动重试。
            self.sent_tool_called = bool(getattr(self.tool_bridge, "sent_any", False))
        # 未知工具没有可执行 Function，Agno 此时会尝试继续。结束这个批次，
        # 让 NeoBot 注入排队消息和视觉附件之后再请求，不重复请求上游。
        if self.single_request and self.raw_response is not None:
            return ModelResponse(role="assistant", content="")

        if provider is None:
            raise ModelProviderError(
                message="未配置 chat provider，无法调用模型",
                model_name=self.name or "neobot",
                model_id=self.id or "",
            )
        messages: list[AgnoMessage] = list(args[0] if args else kwargs.get("messages") or [])
        tools = kwargs.get("tools")
        if tools is None and len(args) > 1:
            tools = args[1]
        import asyncio as _asyncio

        # 工具定义先算出来：它同时决定「历史思考要不要回放」（DeepSeek 的 when_tools）
        definitions = self._to_neobot_tools(tools)
        self.raw_request = self._to_neobot_messages(messages, has_tools=bool(definitions))
        try:
            if self.model_caller is None:
                call = provider.chat(self.raw_request, tools=definitions)
            else:
                call = self.model_caller(self.raw_request, definitions)
            async with _asyncio.timeout(self.call_timeout):
                response = await call
        except ModelProviderError:
            raise
        except Exception as exc:
            # provider 的异常语义由编排器定义（重试/降级都在它那边）。只有真正的
            # HTTP 状态错误才转成可重试的 ModelProviderError；其余原样上抛，
            # 避免把普通异常当成 5xx 反复重试。
            self.last_error = exc
            raw_status = getattr(exc, "status_code", None)
            status = int(raw_status) if raw_status is not None else 0
            # 重试门禁：本轮已经发出过消息（send_reply / speak / ...）时，重试会把
            # 同一条回复再发一遍。这类 5xx/429 保持原样上抛，由编排器直接收尾。
            if status not in {429, 500, 502, 503, 504} or self.sent_tool_called:
                raise
            raise ModelProviderError(
                message=str(exc) or type(exc).__name__,
                model_name=self.name or "neobot",
                model_id=self.id or "",
                status_code=status,
            ) from exc
        self.raw_response = response
        if self.response_observer is not None:
            await self.response_observer(self.raw_request, response)
        return self._parse_provider_response(response)

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        raise NotImplementedError("AgnoNeoBotModel 只支持异步调用：请用 arun / aresponse")

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[ModelResponse]:
        raise NotImplementedError("AgnoNeoBotModel 只支持异步调用：请用 arun / aresponse")

    def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        raise NotImplementedError("AgnoNeoBotModel 不支持流式调用，请使用 ainvoke")
