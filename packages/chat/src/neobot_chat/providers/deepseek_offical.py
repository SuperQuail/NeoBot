from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from neobot_chat.reasoning import deepseek_effective_effort
from neobot_chat.reasoning_replay import REPLAY_WHEN_TOOLS, extract_reasoning, replay_switch
from neobot_chat.providers.base import (
    BaseHTTPProvider,
    apply_reasoning_effort,
    normalized_tool_calls,
    sanitize_tool_history,
    set_finish_reason,
)
from neobot_chat.schema.exceptions import NativeVisionUnsupportedError, ProviderError
from neobot_chat.providers.usage import openai_usage_fields
from neobot_chat.providers.vision import contains_images, raise_if_image_unsupported, to_openai_content
from neobot_chat.schema.types import ChatChunk, Message, ToolCall, ToolDefinition


class DeepSeekOfficalProvider(BaseHTTPProvider):
    """DeepSeek 官方 Chat Completions API"""

    #: 思考模式文档要求：**带 ``tools`` 的请求**必须把历史 ``reasoning_content`` 完整回传，
    #: 否则从第二次请求起 400；不带 tools 时官方说会被忽略，那就不发（更保守）。
    reasoning_replay_policy = REPLAY_WHEN_TOOLS

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://api.deepseek.com",
        timeout: float = 120.0,
        temperature: float | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        extra_body: dict[str, Any] | None = None,
        native_vision: bool = False,
        use_system_proxy: bool = False,
        reasoning_effort: str | None = None,
        reasoning_effort_format: str = "openai",
    ):
        super().__init__(
            api_key,
            base_url,
            timeout,
            native_vision=native_vision,
            use_system_proxy=use_system_proxy,
        )
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.top_p = top_p
        self.frequency_penalty = frequency_penalty
        self.presence_penalty = presence_penalty
        self.extra_body = extra_body or {}
        self.reasoning_effort = reasoning_effort
        self.reasoning_effort_format = reasoning_effort_format
        self._claude_format_warned = False

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    @property
    def _is_reasoner(self) -> bool:
        return self.model == "deepseek-reasoner"

    @staticmethod
    def _detect_thinking_format() -> str:
        """自动检测思考模式参数格式。

        根据当前 Provider 类型返回对应的参数格式：
        - DeepSeek / OpenAI 兼容 API → ``"openai"``
        - Anthropic API → ``"anthropic"``

        默认为 ``"openai"`` 格式，子类可重写以适配不同 API。
        """
        return "openai"

    @staticmethod
    def _build_tool_call(
        *, tool_id: object, tool_name: object, arguments: object
    ) -> ToolCall | None:
        if not isinstance(tool_id, str) or not isinstance(tool_name, str):
            return None

        if isinstance(arguments, str):
            parsed_arguments = arguments
        else:
            parsed_arguments = json.dumps(arguments if arguments is not None else {})

        tool_call: ToolCall = {
            "id": tool_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": parsed_arguments,
            },
        }
        return tool_call

    @staticmethod
    def _get_reasoning_content(message: Message) -> str | None:
        """历史消息上的思考文本：DeepSeek 命名空间优先，其次中立载体/顶层兼容键。

        统一走 :func:`extract_reasoning`，键路径只有一处实现 —— 之前「生产方写
        ``extensions.deepseek``、消费方读顶层」的错位就是各写一套读法造成的。
        """
        text, _ = extract_reasoning(message.get("extensions"))
        return text

    @staticmethod
    def _set_reasoning_content(message: Message, reasoning_content: str) -> None:
        extensions = message.get("extensions")
        if not isinstance(extensions, dict):
            extensions = {}
            message["extensions"] = extensions
        deepseek = extensions.get("deepseek")
        if not isinstance(deepseek, dict):
            deepseek = {}
            extensions["deepseek"] = deepseek
        deepseek["reasoning_content"] = reasoning_content

    def _serialize_messages(
        self, messages: list[Message], *, allow_reasoning: bool = True
    ) -> list[dict[str, Any]]:
        """neobot 消息 → DeepSeek 请求体消息。

        ``allow_reasoning`` 决定要不要回传历史 ``reasoning_content``：思考模式 + 带
        ``tools`` 的请求必须回传（否则 API 400），不带 tools 时官方会忽略它，那就不发。
        """
        serialized: list[dict[str, Any]] = []
        for message in messages:
            payload: dict[str, Any] = {"role": message["role"]}

            if "content" in message:
                content = message.get("content")
                if message["role"] != "user" and contains_images(content):
                    raise NativeVisionUnsupportedError("DeepSeek only accepts images in user messages")
                payload["content"] = to_openai_content(content)
            if "tool_call_id" in message:
                payload["tool_call_id"] = message["tool_call_id"]
            if "tool_calls" in message:
                tool_calls = message["tool_calls"]
                # 历史里可能留着旧版本/半包产生的空 arguments（非法 JSON），
                # 出口统一归一化为 {}，且不改写调用方持有的消息对象。
                payload["tool_calls"] = (
                    normalized_tool_calls(tool_calls)
                    if isinstance(tool_calls, list)
                    else tool_calls
                )

            if allow_reasoning:
                reasoning_content = self._get_reasoning_content(message)
                if reasoning_content:
                    payload["reasoning_content"] = reasoning_content

            serialized.append(payload)

        return serialized

    def _allow_reasoning_replay(self, tools: list[ToolDefinition] | None) -> bool:
        """本次请求是否回传历史思考：能力是 ``when_tools`` + 排查开关没被关掉。"""
        return bool(tools) and replay_switch() is not False

    async def _raise_for_status_with_body(self, response: httpx.Response) -> None:
        if not response.is_error:
            return
        await raise_if_image_unsupported(response)
        try:
            body = response.text
        except Exception:
            try:
                body = (await response.aread()).decode("utf-8", errors="replace")
            except Exception:
                body = "<unable to read response body>"
        raise ProviderError(f"DeepSeek API error {response.status_code}: {body}")

    def _build_payload(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        serialized = self._serialize_messages(
            messages, allow_reasoning=self._allow_reasoning_replay(tools)
        )
        # 与 OpenAI 兼容出口同一道兜底：历史里的重复 / 孤立 tool_call_id 一律清理干净。
        serialized, dropped = sanitize_tool_history(serialized)
        if dropped:
            try:
                self._logger.warning(
                    "模型请求历史含重复或孤立的工具调用，已在出口清理",
                    dropped=dropped,
                    message_count=len(serialized),
                    model=self.model,
                )
            except Exception:
                pass
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": serialized,
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        # 思考开关只跟模型本身走：reasoner 开，其余关；配置项已删除，无人能改它。
        payload["thinking"] = {"type": "enabled" if self._is_reasoner else "disabled"}

        self._apply_payload_options(
            payload,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            top_p=self.top_p,
            frequency_penalty=self.frequency_penalty,
            presence_penalty=self.presence_penalty,
            extra_body=dict(self.extra_body),
        )
        if self.reasoning_effort:
            if str(self.reasoning_effort_format).strip().casefold() == "claude":
                # DeepSeek /chat/completions 没有 output_config；配置层已拦截，这里兜底直接调用方。
                if not self._claude_format_warned:
                    self._logger.warning(
                        "DeepSeek Chat Completions 不支持 Claude 系 output_config.effort，已忽略推理强度"
                    )
                    self._claude_format_warned = True
            else:
                # DeepSeek 只认 low/high/max：其余档位按官方映射归并（xhigh→max）。
                effort = deepseek_effective_effort(self.reasoning_effort)
                if effort:
                    apply_reasoning_effort(
                        payload, effort, output_format=self.reasoning_effort_format
                    )
        return payload

    def _parse_message(self, raw_message: dict[str, Any]) -> Message:
        content = raw_message.get("content")
        reasoning_content = raw_message.get("reasoning_content")
        result: Message = {
            "role": "assistant",
            "content": content,
        }
        if isinstance(reasoning_content, str) and reasoning_content:
            self._set_reasoning_content(result, reasoning_content)

        tool_calls: list[ToolCall] = []
        # A no-tool completion may explicitly return JSON null.
        for tc in (raw_message.get("tool_calls") or []):
            function = tc.get("function", {})
            tool_call = self._build_tool_call(
                tool_id=tc.get("id"),
                tool_name=function.get("name"),
                arguments=function.get("arguments"),
            )
            if tool_call is not None:
                tool_calls.append(tool_call)

        if tool_calls:
            result["tool_calls"] = normalized_tool_calls(tool_calls)
        return result

    async def chat(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Message:
        data = await self._request_with_retry(
            "POST",
            "/chat/completions",
            json=self._build_payload(messages, tools, stream=False),
            check_status=self._raise_for_status_with_body,
            retry_empty_choices=True,
        )
        choice = data["choices"][0]
        result = self._parse_message(choice["message"])
        set_finish_reason(result, choice.get("finish_reason"))

        usage = data.get("usage")
        if isinstance(usage, dict):
            extensions = dict(result.get("extensions") or {})
            # prompt_cache_hit_tokens / prompt_cache_miss_tokens 是 DeepSeek 的原生字段，
            # 归一化顺带兜住「DeepSeek 兼容网关改用 prompt_tokens_details」的写法。
            extensions["usage"] = openai_usage_fields(usage)
            result["extensions"] = extensions

        return result

    async def stream(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> AsyncIterator[ChatChunk]:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_map: dict[int, ToolCall] = {}
        stream_usage: dict[str, Any] | None = None
        finish_reason: str | None = None

        async for line in self._stream_with_retry(
            "POST",
            "/chat/completions",
            json=self._build_payload(messages, tools, stream=True),
            check_status=self._raise_for_status_with_body,
        ):
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                break
            if not data_str or not data_str.startswith("{"):
                continue
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            choices = data.get("choices", [])
            usage_data = data.get("usage")
            if isinstance(usage_data, dict):
                stream_usage = openai_usage_fields(usage_data)
            if not choices:
                continue
            chunk_finish_reason = choices[0].get("finish_reason")
            if isinstance(chunk_finish_reason, str) and chunk_finish_reason:
                finish_reason = chunk_finish_reason
            delta = choices[0].get("delta", {})
            reasoning_content = delta.get("reasoning_content")
            if isinstance(reasoning_content, str) and reasoning_content:
                reasoning_parts.append(reasoning_content)
                yield ChatChunk(reasoning_delta=reasoning_content)

            content = delta.get("content")
            if isinstance(content, str) and content:
                content_parts.append(content)
                yield ChatChunk(delta=content)

            for tc_delta in (delta.get("tool_calls") or []):
                idx = tc_delta.get("index")
                if not isinstance(idx, int):
                    continue
                if idx not in tool_calls_map:
                    tool_call = self._build_tool_call(
                        tool_id=tc_delta.get("id", ""),
                        tool_name="",
                        arguments="",
                    )
                    if tool_call is None:
                        continue
                    tool_calls_map[idx] = tool_call
                entry = tool_calls_map[idx]
                fn = tc_delta.get("function", {})
                name = fn.get("name")
                if isinstance(name, str) and name:
                    entry["function"]["name"] += name
                arguments = fn.get("arguments")
                if isinstance(arguments, str) and arguments:
                    entry["function"]["arguments"] += arguments

        message: Message = {
            "role": "assistant",
            "content": "".join(content_parts) or None,
        }
        set_finish_reason(message, finish_reason)
        if reasoning_parts:
            self._set_reasoning_content(message, "".join(reasoning_parts))
        if tool_calls_map:
            message["tool_calls"] = normalized_tool_calls(
                [tool_calls_map[i] for i in sorted(tool_calls_map)]
            )
        if stream_usage is not None:
            extensions = dict(message.get("extensions") or {})
            extensions["usage"] = stream_usage
            message["extensions"] = extensions
        yield ChatChunk(message=message)

    async def get_balance(self) -> dict[str, Any]:
        """查询 DeepSeek 账户余额。"""
        return await self._request_with_retry(
            "GET",
            "/user/balance",
            check_status=self._raise_for_status_with_body,
            retry_rate_limit=False,
        )


DeepSeekOfficialProvider = DeepSeekOfficalProvider
