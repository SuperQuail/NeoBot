from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from neobot_chat.providers.base import (
    BaseHTTPProvider,
    apply_reasoning_effort,
    normalized_tool_calls,
    sanitize_tool_history,
    set_finish_reason,
)
from neobot_chat.providers.usage import openai_usage_fields
from neobot_chat.providers.vision import to_openai_content
from neobot_chat.reasoning_replay import REPLAY_NEVER, with_reasoning
from neobot_chat.schema.types import ChatChunk, Message, ToolCall, ToolDefinition


class OpenAIProvider(BaseHTTPProvider):
    """OpenAI Chat Completions API 实现"""

    #: OpenAI Chat Completions 没有 reasoning 输入字段（o 系列只用 ``reasoning.effort``
    #: 控制强度，不回传内容），硬塞 ``reasoning_content`` 会被严格端点判 400。
    #: 第三方网关（SiliconFlow / OpenRouter 等）即便**返回**思考，也不可假定它能收回去。
    reasoning_replay_policy = REPLAY_NEVER

    @staticmethod
    def _reasoning_text(payload: dict[str, Any]) -> str | None:
        """从响应/增量里取思考文本。

        兼容两种命名：DeepSeek 系网关的 ``reasoning_content``，以及 OpenRouter 一系的
        ``reasoning``（可能是字符串，也可能是分段数组）。只为「看得到思考」，不回放。
        """
        for key in ("reasoning_content", "reasoning", "thinking"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, list):
                parts = [
                    str(block.get("text") or block.get("content") or "")
                    for block in value
                    if isinstance(block, dict)
                ]
                text = "".join(parts)
                if text:
                    return text
        return None

    @classmethod
    def _with_reasoning(cls, message: Message, text: str | None) -> Message:
        """把思考挂到消息的中立载体上（只供观测/落库，不回放给 API）。"""
        if not text:
            return message
        message["extensions"] = with_reasoning(message.get("extensions"), text=text, provider="openai")
        return message

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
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

    def _build_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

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

    def _build_payload(
        self,
        messages: list[Message],
        tools: list[ToolDefinition] | None,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        serialized: list[dict[str, Any]] = []
        for message in messages:
            item = {key: value for key, value in message.items() if key != "extensions"}
            item["content"] = to_openai_content(message.get("content"))
            # 历史里可能留着旧版本/半包产生的空 arguments（非法 JSON），
            # 出口统一归一化为 {}，且不改写调用方持有的消息对象。
            tool_calls = item.get("tool_calls")
            if isinstance(tool_calls, list):
                item["tool_calls"] = normalized_tool_calls(tool_calls)
            serialized.append(item)

        # 历史可能带着旧版本写出来的重复 / 孤立 tool_call_id（上游会直接 400）：
        # 请求出口兜底清理，保证每条出站请求都满足「id 唯一 + 调用与回执配对」。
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
        }
        if stream:
            payload["stream"] = True
        self._apply_payload_options(
            payload,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            top_p=self.top_p,
            frequency_penalty=self.frequency_penalty,
            presence_penalty=self.presence_penalty,
            extra_body=self.extra_body,
        )
        # 顶层显式推理强度优先于 extra_body 里的同名 / 同义键
        apply_reasoning_effort(payload, self.reasoning_effort, output_format=self.reasoning_effort_format)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        return payload

    async def chat(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Message:
        payload = self._build_payload(messages, tools, stream=False)

        data = await self._request_with_retry(
            "POST", "/chat/completions", json=payload, retry_empty_choices=True
        )

        raw_choice = data["choices"][0]
        choice = raw_choice["message"]
        content = choice.get("content")
        result: Message = {
            "role": "assistant",
            "content": content,
        }

        tool_calls: list[ToolCall] = []
        # A no-tool completion may explicitly return JSON null.
        for tc in (choice.get("tool_calls") or []):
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

        self._with_reasoning(result, self._reasoning_text(choice))

        set_finish_reason(result, raw_choice.get("finish_reason"))

        usage = data.get("usage")
        if isinstance(usage, dict):
            extensions = dict(result.get("extensions") or {})
            # 缓存命中（prompt_tokens_details.cached_tokens 等）必须归一化，
            # 否则统计页的命中率恒为 0（口径见 providers/usage.py）
            extensions["usage"] = openai_usage_fields(usage)
            result["extensions"] = extensions

        return result

    # ── 流式 API ──

    async def stream(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> AsyncIterator[ChatChunk]:
        payload = self._build_payload(messages, tools, stream=True)

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_map: dict[int, ToolCall] = {}
        finish_reason: str | None = None
        stream_usage: dict[str, Any] | None = None

        async for line in self._stream_with_retry(
            "POST", "/chat/completions", json=payload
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
            usage_data = data.get("usage")
            if isinstance(usage_data, dict):
                # 流式 usage 通常在最后一个 chunk（stream_options.include_usage）
                stream_usage = openai_usage_fields(usage_data)
            choices = data.get("choices", [])
            if not choices:
                continue
            chunk_finish_reason = choices[0].get("finish_reason")
            if isinstance(chunk_finish_reason, str) and chunk_finish_reason:
                finish_reason = chunk_finish_reason
            delta = choices[0].get("delta", {})

            reasoning_delta = self._reasoning_text(delta)
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
                yield ChatChunk(reasoning_delta=reasoning_delta)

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
        self._with_reasoning(message, "".join(reasoning_parts) or None)
        if tool_calls_map:
            message["tool_calls"] = normalized_tool_calls(
                [tool_calls_map[i] for i in sorted(tool_calls_map)]
            )
        if stream_usage is not None:
            extensions = dict(message.get("extensions") or {})
            extensions["usage"] = stream_usage
            message["extensions"] = extensions
        yield ChatChunk(message=message)
