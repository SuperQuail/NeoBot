from __future__ import annotations

import json
import random
from collections.abc import AsyncIterator
from typing import Any

import httpx

from neobot_chat.providers.base import (
    BaseHTTPProvider,
    apply_reasoning_effort,
    normalized_tool_calls,
    set_finish_reason,
)
from neobot_chat.schema.exceptions import NativeVisionUnsupportedError, ProviderError
from neobot_chat.providers.vision import contains_images, raise_if_image_unsupported, to_openai_content
from neobot_chat.schema.types import ChatChunk, Message, ToolCall, ToolDefinition


class DeepSeekOfficalProvider(BaseHTTPProvider):
    """DeepSeek 官方 Chat Completions API"""

    _THINKING_MODE_KEY = "__deepseek_thinking_mode__"
    _REASONING_EFFORT_KEY = "__deepseek_reasoning_effort__"
    _THINKING_PROBABILITY_KEY = "__deepseek_random_thinking_probability__"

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

    def _resolve_extra_body(self) -> tuple[dict[str, Any], str, str | None, float]:
        extra_body = dict(self.extra_body)

        thinking_mode = self._normalize_thinking_mode(
            extra_body.pop(
                self._THINKING_MODE_KEY,
                extra_body.pop(
                    "deepseek_thinking_mode",
                    True if self._is_reasoner else False,
                ),
            )
        )

        reasoning_effort_raw = extra_body.pop(
            self._REASONING_EFFORT_KEY,
            extra_body.pop("deepseek_reasoning_effort", extra_body.pop("reasoning_effort", None)),
        )
        reasoning_effort = (
            str(reasoning_effort_raw).strip().casefold()
            if reasoning_effort_raw is not None
            else None
        )
        reasoning_effort = self._normalize_reasoning_effort(reasoning_effort)

        probability_raw = extra_body.pop(
            self._THINKING_PROBABILITY_KEY,
            extra_body.pop("deepseek_random_thinking_probability", 0.6),
        )
        try:
            thinking_probability = float(probability_raw)
        except (TypeError, ValueError):
            thinking_probability = 0.6
        thinking_probability = max(0.0, min(1.0, thinking_probability))

        extra_body.pop("thinking", None)
        return extra_body, thinking_mode, reasoning_effort, thinking_probability

    def _build_thinking_payload(self) -> tuple[dict[str, str], str | None, dict[str, Any]]:
        extra_body, thinking_mode, reasoning_effort, thinking_probability = (
            self._resolve_extra_body()
        )

        # 顶层显式值优先于 settings 注入的私有键：推理强度是用户直接选的，不是兼容层默认值
        if self.reasoning_effort:
            reasoning_effort = self._normalize_reasoning_effort(self.reasoning_effort.strip().casefold())

        enabled = thinking_mode == "true"
        if thinking_mode == "random":
            enabled = random.random() < thinking_probability

        thinking_payload = {"type": "enabled" if enabled else "disabled"}
        effective_reasoning_effort = reasoning_effort if enabled else None
        return thinking_payload, effective_reasoning_effort, extra_body

    @staticmethod
    def _normalize_thinking_mode(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        normalized = str(value).strip().casefold()
        if normalized in {"true", "1", "yes", "on", "enabled", "enable"}:
            return "true"
        if normalized == "random":
            return "random"
        return "false"

    @staticmethod
    def _normalize_reasoning_effort(value: str | None) -> str | None:
        """标准化思考强度值：DeepSeek 只认 high / max，其余档位按档位就近归并。

        none / minimal / low / medium 归为 high（关闭思考请用 thinking_mode），
        xhigh 归为 max，high / max 原样。
        """
        if value is None:
            return None
        if value in {"none", "minimal", "low", "medium"}:
            return "high"
        if value == "xhigh":
            return "max"
        if value in {"high", "max"}:
            return value
        return None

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
        extensions = message.get("extensions")
        if not isinstance(extensions, dict):
            return None
        deepseek = extensions.get("deepseek")
        if not isinstance(deepseek, dict):
            return None
        reasoning_content = deepseek.get("reasoning_content")
        return (
            reasoning_content
            if isinstance(reasoning_content, str) and reasoning_content
            else None
        )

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

    def _serialize_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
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

            reasoning_content = self._get_reasoning_content(message)
            if reasoning_content:
                payload["reasoning_content"] = reasoning_content

            serialized.append(payload)

        return serialized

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
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._serialize_messages(messages),
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        thinking_payload, reasoning_effort, extra_body = self._build_thinking_payload()
        payload["thinking"] = thinking_payload

        self._apply_payload_options(
            payload,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            top_p=self.top_p,
            frequency_penalty=self.frequency_penalty,
            presence_penalty=self.presence_penalty,
            extra_body=extra_body,
        )
        if reasoning_effort is not None:
            if self.reasoning_effort and str(self.reasoning_effort_format).strip().casefold() == "claude":
                # DeepSeek /chat/completions 没有 output_config；配置层已拦截，这里兜底直接调用方。
                if not self._claude_format_warned:
                    self._logger.warning(
                        "DeepSeek Chat Completions 不支持 Claude 系 output_config.effort，已忽略推理强度"
                    )
                    self._claude_format_warned = True
            else:
                # 顶层显式值自带格式；未配置时沿用子类的自动检测（旧路径行为不变）。
                output_format = (
                    self.reasoning_effort_format
                    if self.reasoning_effort
                    else self._detect_thinking_format()
                )
                apply_reasoning_effort(payload, reasoning_effort, output_format=output_format)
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
            extensions["usage"] = {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
                "cache_hit_tokens": usage.get("prompt_cache_hit_tokens", 0),
                "cache_miss_tokens": usage.get("prompt_cache_miss_tokens", 0),
            }
            completion_tokens_details = usage.get("completion_tokens_details")
            if isinstance(completion_tokens_details, dict):
                extensions["usage"]["completion_tokens_details"] = completion_tokens_details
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
                stream_usage = {
                    "input_tokens": usage_data.get("prompt_tokens", 0),
                    "output_tokens": usage_data.get("completion_tokens", 0),
                    "cache_hit_tokens": usage_data.get("prompt_cache_hit_tokens", 0),
                    "cache_miss_tokens": usage_data.get("prompt_cache_miss_tokens", 0),
                }
                completion_tokens_details = usage_data.get("completion_tokens_details")
                if isinstance(completion_tokens_details, dict):
                    stream_usage["completion_tokens_details"] = completion_tokens_details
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
