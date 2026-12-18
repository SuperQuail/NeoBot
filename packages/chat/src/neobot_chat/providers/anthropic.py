from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from neobot_chat.providers.base import (
    BaseHTTPProvider,
    apply_reasoning_effort,
    normalize_anthropic_stop_reason,
    sanitize_tool_history,
    set_finish_reason,
    tool_arguments_object,
    tool_arguments_text,
)
from neobot_chat.providers.usage import anthropic_usage_fields
from neobot_chat.providers.vision import contains_images, to_anthropic_content
from neobot_chat.reasoning_replay import REPLAY_ALWAYS, replay_switch, with_reasoning
from neobot_chat.schema.exceptions import NativeVisionUnsupportedError
from neobot_chat.schema.types import ChatChunk, Message, ToolCall, ToolDefinition

#: 思考块类型：只有这两种能被原样回传（``thinking`` 必须带 ``signature``）
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


class AnthropicProvider(BaseHTTPProvider):
    """Anthropic Messages API 实现"""

    #: Anthropic extended thinking：带 ``tool_use`` 的多轮必须把 history 里的
    #: ``thinking`` / ``redacted_thinking`` 块（含签名）原样回传，否则 API 报
    #: ``Expected thinking ... but found text`` / 签名校验失败。
    reasoning_replay_policy = REPLAY_ALWAYS
    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com",
        max_tokens: int = 4096,
        timeout: float = 120.0,
        temperature: float | None = None,
        top_p: float | None = None,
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
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.top_p = top_p
        self.extra_body = extra_body or {}
        self.reasoning_effort = reasoning_effort
        # Anthropic Messages API 只接受 output_config.effort；配置层的格式名仅用于日志
        self.reasoning_effort_format = reasoning_effort_format

    def _build_headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

    # ── 格式转换：OpenAI → Anthropic ──

    def _convert_messages(
        self, messages: list[Message]
    ) -> tuple[str | None, list[dict]]:
        # 出站兜底：重复 / 孤立的 tool_call_id 在 Anthropic 同样非法（tool_use id 必须
        # 唯一且每个 tool_result 对应一个 tool_use），先在入口清理干净再转换。
        messages, dropped = sanitize_tool_history(list(messages))
        if dropped:
            try:
                self._logger.warning(
                    "模型请求历史含重复或孤立的工具调用，已在出口清理",
                    dropped=dropped,
                    message_count=len(messages),
                    model=self.model,
                )
            except Exception:
                pass
        system_parts: list[str] = []
        converted: list[dict] = []
        for msg in messages:
            match msg["role"]:
                case "system":
                    content = msg.get("content")
                    if contains_images(content):
                        raise NativeVisionUnsupportedError("Anthropic system messages cannot contain images")
                    if isinstance(content, str) and content:
                        system_parts.append(content)
                    elif isinstance(content, list):
                        system_parts.extend(
                            block["text"] for block in content
                            if isinstance(block, dict) and block.get("type") == "text"
                        )
                case "assistant":
                    converted.append(self._convert_assistant_msg(msg))
                case "tool":
                    converted.append(self._convert_tool_msg(msg))
                case _:
                    converted.append({"role": "user", "content": to_anthropic_content(msg.get("content"))})
        system = "\n\n".join(system_parts) if system_parts else None
        return system, converted

    def _convert_assistant_msg(self, msg: Message) -> dict:
        # 思考块必须排在 text / tool_use 之前，且逐字节保持原样（含 signature）
        blocks: list[dict] = self._replay_thinking_blocks(msg)
        content = msg.get("content")
        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list) or contains_images(content):
            blocks.extend(to_anthropic_content(content))
        for tc in msg.get("tool_calls", []):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": tc["id"],
                    "name": tc["function"]["name"],
                    # 历史里的参数可能来自旧版本（空串）或半包（坏 JSON）：
                    # 这里绝不抛异常，坏数据按无参数重放并留日志，避免整段会话
                    # 从这一轮起每轮都在发请求前失败。
                    "input": tool_arguments_object(
                        tc["function"]["arguments"],
                        on_invalid=self._report_invalid_tool_arguments,
                    ),
                }
            )
        return {"role": "assistant", "content": blocks}

    def _report_invalid_tool_arguments(self, raw: str, reason: str) -> None:
        """损坏的工具参数被按空对象重放时留痕（与「本来就无参数」区分开）。"""
        self._logger.warning(
            "历史中的工具参数无法解析，已按无参数 {} 重放；原始参数保留在历史中",
            raw_arguments=raw[:200],
            reason=reason,
        )

    def _replay_thinking_blocks(self, msg: Message) -> list[dict]:
        """历史 assistant 消息里可以原样回传的思考块。

        只认 provider 命名空间里存下来的**原始块**（``extensions["anthropic"].thinking_blocks``）：
        ``thinking`` 块必须带签名，光有文本是无法回传的（API 会报签名校验失败）。
        没有块就不放 —— 宁可少回传，也不要把伪造的思考块发给 Anthropic。

        排查开关 ``NEOBOT_REASONING_REPLAY=off`` 时整体关掉。
        """
        if replay_switch() is False:
            return []
        extensions = msg.get("extensions")
        if not isinstance(extensions, dict):
            return []
        anthropic = extensions.get("anthropic")
        if not isinstance(anthropic, dict):
            return []
        raw_blocks = anthropic.get("thinking_blocks")
        if not isinstance(raw_blocks, list):
            return []
        blocks: list[dict] = []
        for block in raw_blocks:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or "") not in _THINKING_BLOCK_TYPES:
                continue
            if block["type"] == "thinking":
                # 签名是回传的必备条件：缺签名的块会被 API 拒绝，且会污染整段会话
                signature = block.get("signature")
                if not isinstance(signature, str) or not signature:
                    continue
            blocks.append(dict(block))
        return blocks

    @staticmethod
    def _convert_tool_msg(msg: Message) -> dict:
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": msg["tool_call_id"],
                    "content": to_anthropic_content(msg["content"]),
                }
            ],
        }

    @staticmethod
    def _convert_tools(tools: list[ToolDefinition]) -> list[dict]:
        return [
            {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"].get("parameters", {"type": "object"}),
            }
            for t in tools
        ]

    # ── API 调用 ──

    async def chat(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Message:
        system, converted_messages = self._convert_messages(messages)

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": converted_messages,
        }
        self._apply_payload_options(
            payload,
            temperature=self.temperature,
            top_p=self.top_p,
            extra_body=self.extra_body,
        )
        # 顶层显式推理强度优先于 extra_body；Anthropic 只有 output_config.effort 这一种写法
        apply_reasoning_effort(payload, self.reasoning_effort, output_format="claude")
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = self._convert_tools(tools)

        data = await self._request_with_retry("POST", "/v1/messages", json=payload)
        result = self._parse_response(data)
        set_finish_reason(result, normalize_anthropic_stop_reason(data.get("stop_reason")))

        usage = data.get("usage")
        if isinstance(usage, dict):
            extensions = dict(result.get("extensions") or {})
            # cache_read_input_tokens / cache_creation_input_tokens 必须归一化：
            # Anthropic 的 input_tokens 不含缓存读写，不补回来命中率与计费都失真
            extensions["usage"] = anthropic_usage_fields(usage)
            result["extensions"] = extensions

        return result

    @staticmethod
    def _parse_response(data: dict) -> Message:
        result: Message = {"role": "assistant", "content": None}
        tool_calls: list[ToolCall] = []
        thinking_parts: list[str] = []
        redacted_parts: list[str] = []
        thinking_blocks: list[dict] = []

        for block in data.get("content", []):
            block_type = block.get("type")
            match block_type:
                case "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        result["content"] = text
                case "tool_use":
                    tool_call = AnthropicProvider._build_tool_call(
                        tool_id=block.get("id"),
                        tool_name=block.get("name"),
                        arguments=tool_arguments_text(block.get("input")),
                    )
                    if tool_call is not None:
                        tool_calls.append(tool_call)
                case "thinking":
                    text = block.get("thinking")
                    if isinstance(text, str) and text:
                        thinking_parts.append(text)
                    # 原始块（含 signature）原样留存：下一轮带 tool_use 时必须回传
                    if isinstance(block.get("signature"), str) and block["signature"]:
                        thinking_blocks.append(dict(block))
                case "redacted_thinking":
                    data_field = block.get("data")
                    if isinstance(data_field, str) and data_field:
                        redacted_parts.append(data_field)
                    thinking_blocks.append(dict(block))

        if tool_calls:
            result["tool_calls"] = tool_calls
        extensions = dict(result.get("extensions") or {})
        if thinking_blocks:
            extensions["anthropic"] = {"thinking_blocks": thinking_blocks}
        message = with_reasoning(
            extensions,
            text="".join(thinking_parts) or None,
            redacted="".join(redacted_parts) or None,
            provider="anthropic",
        )
        if message:
            result["extensions"] = message
        return result

    @staticmethod
    def _build_tool_call(
        *, tool_id: object, tool_name: object, arguments: str
    ) -> ToolCall | None:
        if not isinstance(tool_id, str) or not isinstance(tool_name, str):
            return None
        tool_call: ToolCall = {
            "id": tool_id,
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        return tool_call

    # ── 流式 API ──

    async def stream(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> AsyncIterator[ChatChunk]:
        system, converted_messages = self._convert_messages(messages)

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": converted_messages,
            "stream": True,
        }
        self._apply_payload_options(
            payload,
            temperature=self.temperature,
            top_p=self.top_p,
            extra_body=self.extra_body,
        )
        # 与 chat() 一致：Anthropic 只认 output_config.effort
        apply_reasoning_effort(payload, self.reasoning_effort, output_format="claude")
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = self._convert_tools(tools)

        content_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        thinking_parts: list[str] = []
        thinking_signature: list[str] = []
        current_thinking: list[str] = []
        redacted_parts: list[str] = []
        thinking_blocks: list[dict] = []
        in_thinking = False
        current_tool: ToolCall | None = None
        # content_block_start 里带的初始 input：无参工具不会有 input_json_delta，
        # 它必须成为最终的 arguments，否则会留下空串（非法 JSON）。
        current_tool_input: object = None
        finish_reason: str | None = None
        stream_usage: dict[str, Any] | None = None

        event_type = ""
        async for line in self._stream_with_retry(
            "POST", "/v1/messages", json=payload
        ):
            if line.startswith("event: "):
                event_type = line[7:]
                continue
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            if not data_str or not data_str.startswith("{"):
                continue
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            match event_type:
                case "message_start":
                    # 输入/缓存用量在 message_start 里先下发一次
                    usage_start = (data.get("message") or {}).get("usage")
                    if isinstance(usage_start, dict):
                        stream_usage = dict(usage_start)

                case "content_block_start":
                    block = data.get("content_block", {})
                    block_type = block.get("type")
                    if block_type == "tool_use":
                        current_tool = self._build_tool_call(
                            tool_id=block.get("id"),
                            tool_name=block.get("name"),
                            # 累加器从空串开始：input_json_delta 携带的是完整 JSON 串，
                            # 若先用初始 input 播种再追加，会拼出非法的拼接 JSON。
                            arguments="",
                        )
                        current_tool_input = block.get("input")
                    elif block_type == "thinking":
                        in_thinking = True
                        thinking_signature = []
                        current_thinking = []
                        initial = block.get("thinking")
                        if isinstance(initial, str) and initial:
                            current_thinking.append(initial)
                            thinking_parts.append(initial)
                            yield ChatChunk(reasoning_delta=initial)
                    elif block_type == "redacted_thinking":
                        payload_data = block.get("data")
                        if isinstance(payload_data, str) and payload_data:
                            redacted_parts.append(payload_data)
                            thinking_blocks.append(dict(block))

                case "content_block_delta":
                    delta = data.get("delta", {})
                    delta_type = delta.get("type")
                    if delta_type == "text_delta":
                        text = delta.get("text")
                        if isinstance(text, str) and text:
                            content_parts.append(text)
                            yield ChatChunk(delta=text)
                    elif delta_type == "thinking_delta":
                        text = delta.get("thinking")
                        if isinstance(text, str) and text:
                            current_thinking.append(text)
                            thinking_parts.append(text)
                            yield ChatChunk(reasoning_delta=text)
                    elif delta_type == "signature_delta":
                        signature = delta.get("signature")
                        if isinstance(signature, str) and signature:
                            thinking_signature.append(signature)
                    elif delta_type == "input_json_delta" and current_tool:
                        partial_json = delta.get("partial_json")
                        if isinstance(partial_json, str):
                            current_tool["function"]["arguments"] += partial_json

                case "content_block_stop":
                    if in_thinking:
                        # 签名只在流末尾以 signature_delta 下发；没有签名就不留块
                        signature = "".join(thinking_signature)
                        if signature:
                            thinking_blocks.append(
                                {
                                    "type": "thinking",
                                    "thinking": "".join(current_thinking),
                                    "signature": signature,
                                }
                            )
                        in_thinking = False
                        thinking_signature = []
                        current_thinking = []
                    if current_tool:
                        if not current_tool["function"]["arguments"].strip():
                            # 没有任何增量 = 无参工具，用初始 input（通常为空对象）收尾。
                            current_tool["function"]["arguments"] = tool_arguments_text(
                                current_tool_input
                            )
                        tool_calls.append(current_tool)
                        current_tool = None
                        current_tool_input = None

                case "message_delta":
                    # stop_reason 只在 message_delta 里下发（content_block_* 里没有）。
                    stop_reason = data.get("delta", {}).get("stop_reason")
                    normalized = normalize_anthropic_stop_reason(stop_reason)
                    if normalized is not None:
                        finish_reason = normalized
                    usage_delta = data.get("usage")
                    if isinstance(usage_delta, dict):
                        stream_usage = {**(stream_usage or {}), **usage_delta}

                case "message_stop":
                    break

        message: Message = {
            "role": "assistant",
            "content": "".join(content_parts) or None,
        }
        set_finish_reason(message, finish_reason)
        if tool_calls:
            message["tool_calls"] = tool_calls
        extensions = dict(message.get("extensions") or {})
        if thinking_blocks:
            extensions["anthropic"] = {"thinking_blocks": thinking_blocks}
        extensions = with_reasoning(
            extensions,
            text="".join(thinking_parts) or None,
            redacted="".join(redacted_parts) or None,
            provider="anthropic",
        )
        if stream_usage is not None:
            extensions["usage"] = anthropic_usage_fields(stream_usage)
        if extensions:
            message["extensions"] = extensions
        yield ChatChunk(message=message)
