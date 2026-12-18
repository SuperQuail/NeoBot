"""出站历史工具调用清理 + 4xx 响应体可观测性回归。

对应 2026-12-18 自修复报告：会话历史里的同一个 ``tool_call_id`` 被重复写入后，
OpenAI 兼容上游直接 400；脏数据已经在在线库里，请求出口必须兜底清理。同时
``_request_with_retry`` 之前只抛「400 Bad Request」，响应体只能靠外部网关日志
反推。
"""

from __future__ import annotations

import httpx
import pytest

from neobot_chat.providers.anthropic import AnthropicProvider
from neobot_chat.providers.base import sanitize_tool_history
from neobot_chat.providers.deepseek_offical import DeepSeekOfficalProvider
from neobot_chat.providers.openai import OpenAIProvider


class _RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[tuple[str, dict]] = []

    def bind(self, **ctx):
        return self

    def debug(self, msg: str, **kw) -> None:
        return None

    def info(self, msg: str, **kw) -> None:
        return None

    def warning(self, msg: str, **kw) -> None:
        self.warnings.append((msg, kw))

    def error(self, msg: str, **kw) -> None:
        return None

    def exception(self, msg: str, **kw) -> None:
        return None


def _call(call_id: str, arguments: str = "{}") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "send_reply", "arguments": arguments},
    }


def _dirty_history() -> list[dict]:
    """现场形态：同一个 call id 的 assistant 声明与 tool 回执各出现两次。"""
    return [
        {"role": "user", "content": "我是不是能省点钱了"},
        {"role": "assistant", "content": "", "tool_calls": [_call("call-dup", '{"text": "谢谢爸爸喵"}')]},
        {"role": "tool", "tool_call_id": "call-dup", "content": "原始结果"},
        {"role": "assistant", "content": "", "tool_calls": [_call("call-dup", '{"text": "那我是不是能省点钱了"}')]},
        {"role": "tool", "tool_call_id": "call-dup", "content": '{"ok": true, "value": "原始结果"}'},
        {"role": "user", "content": "新的问题"},
    ]


def test_sanitize_keeps_first_duplicate_and_drops_later_pair():
    history = _dirty_history()

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped > 0
    # 首次出现的 assistant 调用 + 首批 tool 回执保留，重复的一对丢弃
    assert [message["role"] for message in cleaned] == [
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert cleaned[1]["tool_calls"][0]["id"] == "call-dup"
    assert cleaned[1]["tool_calls"][0]["function"]["arguments"] == '{"text": "谢谢爸爸喵"}'
    assert cleaned[2]["content"] == "原始结果"
    # 输入对象不被改写
    assert len(history) == 6


def test_sanitize_drops_orphan_and_duplicate_tool_results():
    history = [
        {"role": "assistant", "content": "", "tool_calls": [_call("call-1")]},
        {"role": "tool", "tool_call_id": "call-1", "content": "ok"},
        {"role": "tool", "tool_call_id": "call-1", "content": "重复回执"},
        {"role": "tool", "tool_call_id": "call-orphan", "content": "孤立回执"},
        {"role": "user", "content": "下一轮"},
    ]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 2
    assert [message["role"] for message in cleaned] == ["assistant", "tool", "user"]
    assert [message.get("tool_call_id") for message in cleaned if message["role"] == "tool"] == ["call-1"]


def test_sanitize_dedupes_within_one_assistant_message():
    history = [
        {"role": "assistant", "content": None, "tool_calls": [_call("same"), _call("same")]},
        {"role": "tool", "tool_call_id": "same", "content": "ok"},
        {"role": "user", "content": "继续"},
    ]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 1
    assert len(cleaned[0]["tool_calls"]) == 1
    assert len(cleaned) == 3


def test_sanitize_prunes_unanswered_tool_calls_when_tool_messages_exist():
    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_call("call-answered"), _call("call-lost")],
        },
        {"role": "tool", "tool_call_id": "call-answered", "content": "ok"},
        {"role": "user", "content": "继续"},
    ]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 1
    assert [call["id"] for call in cleaned[0]["tool_calls"]] == ["call-answered"]
    assert [message["role"] for message in cleaned] == ["assistant", "tool", "user"]


def test_sanitize_keeps_standalone_assistant_tool_call_without_tool_fragment():
    """不含任何 tool 消息的片段（端到端转换单元测试的合成输入）保持原样。"""
    history = [{"role": "assistant", "content": None, "tool_calls": [_call("call-1")]}]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 0
    assert cleaned == history


def test_sanitize_drops_blank_tool_call_ids():
    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_call(""), _call("call-good")],
        },
        {"role": "tool", "tool_call_id": "call-good", "content": "ok"},
        {"role": "tool", "tool_call_id": "", "content": "missing id"},
    ]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 2
    assert [call["id"] for call in cleaned[0]["tool_calls"]] == ["call-good"]
    assert [message["role"] for message in cleaned] == ["assistant", "tool"]


def test_sanitize_clean_history_is_unchanged():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [_call("call-1")]},
        {"role": "tool", "tool_call_id": "call-1", "content": "ok"},
        {"role": "assistant", "content": "收到"},
    ]

    cleaned, dropped = sanitize_tool_history(history)

    assert dropped == 0
    assert cleaned == history


@pytest.mark.parametrize("provider_cls", [OpenAIProvider, DeepSeekOfficalProvider])
def test_provider_payload_cleans_duplicate_tool_call_ids(provider_cls):
    provider = provider_cls(api_key="k", model="m")
    logger = _RecordingLogger()
    provider._logger = logger
    history = _dirty_history()

    payload = provider._build_payload(history, None, stream=False)

    tool_call_ids = [
        call["id"]
        for message in payload["messages"]
        for call in message.get("tool_calls") or []
    ]
    tool_result_ids = [
        message["tool_call_id"]
        for message in payload["messages"]
        if message.get("role") == "tool"
    ]
    assert tool_call_ids == ["call-dup"]
    assert tool_result_ids == ["call-dup"]
    assert logger.warnings
    assert any("工具调用" in message for message, _fields in logger.warnings)
    # 调用方持有的历史对象保持原样
    assert len(history) == 6
    assert history[1]["tool_calls"][0]["function"]["arguments"] == '{"text": "谢谢爸爸喵"}'


def test_anthropic_conversion_cleans_duplicate_tool_call_ids():
    provider = AnthropicProvider(api_key="k", model="m")
    logger = _RecordingLogger()
    provider._logger = logger

    _system, converted = provider._convert_messages(_dirty_history())

    tool_use_ids = [
        block["id"]
        for message in converted
        for block in message.get("content") or []
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    tool_result_ids = [
        block["tool_use_id"]
        for message in converted
        for block in message.get("content") or []
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]
    assert tool_use_ids == ["call-dup"]
    assert tool_result_ids == ["call-dup"]
    assert logger.warnings


@pytest.mark.asyncio
async def test_openai_4xx_error_message_and_log_include_response_body():
    body = {"error": {"message": "孜然中转站: Invalid request. Duplicate call_id"}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=body)

    provider = OpenAIProvider(api_key="k", model="m")
    logger = _RecordingLogger()
    provider._logger = logger
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.com"
    )
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await provider.chat(_dirty_history())
    finally:
        await provider.close()

    assert "400" in str(exc_info.value)
    assert "Duplicate call_id" in str(exc_info.value)
    assert logger.warnings
    _message, fields = logger.warnings[-1]
    assert fields["status_code"] == 400
    assert "Duplicate call_id" in fields["response_body"]
    # 实际发出的是出口清理后的 4 条消息（重复的一对已去掉，所以计数为 0）
    assert fields["message_count"] == 4
    assert fields["duplicate_tool_call_ids"] == 0


@pytest.mark.asyncio
async def test_openai_4xx_error_body_is_truncated_in_log_and_message():
    long_body = "x" * 2000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=long_body)

    provider = OpenAIProvider(api_key="k", model="m")
    logger = _RecordingLogger()
    provider._logger = logger
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.com"
    )
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await provider.chat([{"role": "user", "content": "hi"}])
    finally:
        await provider.close()

    _message, fields = logger.warnings[-1]
    assert fields["response_body"].endswith("（已截断）")
    assert len(fields["response_body"]) <= 500 + len("…（已截断）")
    assert "已截断" in str(exc_info.value)
    assert len(str(exc_info.value)) < 1000


@pytest.mark.asyncio
async def test_openai_stream_4xx_error_message_and_log_include_response_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "stream duplicate call_id"}})

    provider = OpenAIProvider(api_key="k", model="m")
    logger = _RecordingLogger()
    provider._logger = logger
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.com"
    )
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            async for _chunk in provider.stream([{"role": "user", "content": "hi"}]):
                pass
    finally:
        await provider.close()

    assert "stream duplicate call_id" in str(exc_info.value)
    assert logger.warnings
    _message, fields = logger.warnings[-1]
    assert fields["status_code"] == 400
    assert "stream duplicate call_id" in fields["response_body"]
