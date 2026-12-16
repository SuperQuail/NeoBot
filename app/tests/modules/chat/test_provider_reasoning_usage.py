"""provider 层：思考解析 / 回放落点 / 缓存用量字段。

三件事必须在这里锁死：

1. **缓存命中字段**：OpenAI（``prompt_tokens_details.cached_tokens`` 及常见变体）与
   Anthropic（``cache_read_input_tokens`` / ``cache_creation_input_tokens``）都要归一成
   ``cache_hit_tokens`` / ``cache_miss_tokens``，且 ``input_tokens == hit + miss`` ——
   否则统计面板的命中率恒为 0，Anthropic 还会少算输入 token；
2. **思考解析**：Anthropic 的 ``thinking`` / ``redacted_thinking`` 块（含 signature）、
   OpenAI 兼容网关的 ``reasoning_content`` 都要落进消息的 ``extensions``；
3. **回放落点**：DeepSeek 只在带 ``tools`` 的请求里回传 ``reasoning_content``；
   Anthropic 原样回传带签名的思考块；OpenAI 系一个字段都不加（加了必 400）。
"""

from __future__ import annotations

import httpx
import pytest

from neobot_chat.providers.anthropic import AnthropicProvider
from neobot_chat.providers.deepseek_offical import DeepSeekOfficalProvider
from neobot_chat.providers.openai import OpenAIProvider
from neobot_chat.providers.usage import anthropic_usage_fields, openai_usage_fields
from neobot_chat.reasoning_replay import ENV_REASONING_REPLAY, extract_reasoning

_DEEPSEEK_REASONING_HISTORY = [
    {"role": "user", "content": "问"},
    {
        "role": "assistant",
        "content": "答",
        "extensions": {"reasoning": {"text": "上一轮的思考", "provider": "deepseek"}},
    },
    {"role": "user", "content": "再问"},
]

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "probe_tool",
            "description": "probe",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


def _mock(provider, handler):
    provider._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.com"
    )
    return provider


# ── 1. 缓存用量字段 ────────────────────────────────────────────────


def test_openai_usage_reads_prompt_tokens_details_cached_tokens():
    fields = openai_usage_fields(
        {"prompt_tokens": 1000, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 600}}
    )

    assert fields["input_tokens"] == 1000
    assert fields["cache_hit_tokens"] == 600
    # 必须显式算出未命中：只报命中会让命中率显示成 100%
    assert fields["cache_miss_tokens"] == 400
    assert fields["input_tokens"] == fields["cache_hit_tokens"] + fields["cache_miss_tokens"]


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 1000, "completion_tokens": 10, "input_tokens_details": {"cached_tokens": 600}},
        {"prompt_tokens": 1000, "completion_tokens": 10, "prompt_cache_details": {"cached_tokens": 600}},
        {"prompt_tokens": 1000, "completion_tokens": 10, "cached_tokens": 600},
        {"prompt_tokens": 1000, "completion_tokens": 10, "cache_read_tokens": 600},
        {
            "prompt_tokens": 1000,
            "completion_tokens": 10,
            "prompt_cache_hit_tokens": 600,
            "prompt_cache_miss_tokens": 400,
        },
    ],
    ids=["input_tokens_details", "prompt_cache_details", "top_level", "cache_read", "deepseek_style"],
)
def test_openai_usage_accepts_common_cache_variants(usage):
    fields = openai_usage_fields(usage)

    assert fields["cache_hit_tokens"] == 600
    assert fields["cache_miss_tokens"] == 400


def test_openai_usage_without_cache_fields_is_all_miss():
    """供应商压根没报缓存字段 = 0 命中，miss 必须补成整段输入。

    留 0 的话 hit + miss == 0，``_record_context`` 的 ``hit / (hit + miss)`` 会把
    「0% 命中」当成「无数据」跳过，面板上就没有这一档。
    """
    fields = openai_usage_fields({"prompt_tokens": 30, "completion_tokens": 5})

    assert fields["cache_hit_tokens"] == 0
    assert fields["cache_miss_tokens"] == 30
    assert fields["input_tokens"] == 30
    assert fields["input_tokens"] == fields["cache_hit_tokens"] + fields["cache_miss_tokens"]


def test_openai_usage_zero_hit_rate_is_zero_not_missing():
    """hit 显式报 0（有缓存字段但没命中）同样要算出 miss，命中率是 0% 而非无数据。"""
    fields = openai_usage_fields(
        {"prompt_tokens": 30, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 0}}
    )

    assert fields["cache_hit_tokens"] == 0
    assert fields["cache_miss_tokens"] == 30


def test_openai_usage_zero_input_stays_zero():
    """输入本身为 0 时不能凭空补出 miss（否则 ``input_tokens == hit + miss`` 被破）。"""
    fields = openai_usage_fields({"prompt_tokens": 0, "completion_tokens": 5})

    assert fields["input_tokens"] == 0
    assert fields["cache_hit_tokens"] == 0
    assert fields["cache_miss_tokens"] == 0


def test_openai_usage_full_hit_has_zero_miss():
    """整段输入全命中：miss 补算为 0，命中率 100% 而不是被多算一遍未命中。"""
    fields = openai_usage_fields(
        {"prompt_tokens": 1000, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 1000}}
    )

    assert fields["cache_hit_tokens"] == 1000
    assert fields["cache_miss_tokens"] == 0


def test_openai_usage_keeps_explicit_deepseek_miss():
    """DeepSeek 原生 miss 非 0 时原样保留，不被 input - hit 覆盖。"""
    fields = openai_usage_fields(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 10,
            "prompt_cache_hit_tokens": 600,
            "prompt_cache_miss_tokens": 400,
        }
    )

    assert fields["cache_hit_tokens"] == 600
    assert fields["cache_miss_tokens"] == 400


def test_openai_usage_deepseek_pair_with_zero_miss_recomputes():
    """DeepSeek 把 miss 显式报成 0 但输入里确实还有剩余 → 按 input - hit 补算。"""
    fields = openai_usage_fields(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 10,
            "prompt_cache_hit_tokens": 600,
            "prompt_cache_miss_tokens": 0,
        }
    )

    assert fields["cache_hit_tokens"] == 600
    assert fields["cache_miss_tokens"] == 400


def test_anthropic_usage_reads_cache_read_and_creation():
    fields = anthropic_usage_fields(
        {
            "input_tokens": 50,
            "output_tokens": 20,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 150,
        }
    )

    # Anthropic 的 input_tokens 不含缓存读写 → 总量必须补回来，否则计费少算、命中率虚高
    assert fields["input_tokens"] == 1100
    assert fields["cache_hit_tokens"] == 900
    assert fields["cache_miss_tokens"] == 200
    assert fields["input_tokens"] == fields["cache_hit_tokens"] + fields["cache_miss_tokens"]
    assert fields["output_tokens"] == 20


def test_anthropic_usage_without_cache_is_unchanged():
    fields = anthropic_usage_fields({"input_tokens": 5, "output_tokens": 4096})

    assert fields == {
        "input_tokens": 5,
        "output_tokens": 4096,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": 5,
    }


@pytest.mark.asyncio
async def test_openai_chat_surfaces_cache_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 600},
                    "completion_tokens_details": {"reasoning_tokens": 7},
                },
            },
        )

    provider = _mock(OpenAIProvider(api_key="k", model="m"), handler)
    try:
        message = await provider.chat([{"role": "user", "content": "hi"}])
        usage = message["extensions"]["usage"]
        assert usage["cache_hit_tokens"] == 600
        assert usage["cache_miss_tokens"] == 400
        # reasoning_tokens 的取值口径在 _extract_usage_summary 里
        assert usage["completion_tokens_details"]["reasoning_tokens"] == 7
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_anthropic_chat_surfaces_cache_usage_and_thinking():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "thinking", "thinking": "先想想", "signature": "sig-1"},
                    {"type": "text", "text": "答案"},
                ],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 20,
                    "cache_read_input_tokens": 900,
                    "cache_creation_input_tokens": 150,
                },
            },
        )

    provider = _mock(AnthropicProvider(api_key="k", model="claude"), handler)
    try:
        message = await provider.chat([{"role": "user", "content": "hi"}])
        usage = message["extensions"]["usage"]
        assert usage["cache_hit_tokens"] == 900
        assert usage["cache_miss_tokens"] == 200
        assert usage["input_tokens"] == 1100
        # 思考原文 + 带签名的原始块都留住了
        assert extract_reasoning(message["extensions"]) == ("先想想", None)
        assert message["extensions"]["anthropic"]["thinking_blocks"] == [
            {"type": "thinking", "thinking": "先想想", "signature": "sig-1"}
        ]
    finally:
        await provider.close()


# ── 2. 思考解析 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_openai_chat_keeps_gateway_reasoning_but_never_replays_it():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "hi", "reasoning_content": "网关给的思考"}}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    provider = _mock(OpenAIProvider(api_key="k", model="m"), handler)
    try:
        message = await provider.chat([{"role": "user", "content": "hi"}])
        assert extract_reasoning(message["extensions"])[0] == "网关给的思考"

        # 回放侧必须一个 reasoning 字段都不加（OpenAI 兼容端点会 400）
        replayed = [
            {"role": "user", "content": "hi"},
            {**message, "extensions": message["extensions"]},
            {"role": "user", "content": "再问"},
        ]
        payload = provider._build_payload(replayed, _TOOLS, stream=False)
        for item in payload["messages"]:
            assert "reasoning_content" not in item
            assert "reasoning" not in item
            assert "thinking" not in item
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_openai_stream_surfaces_reasoning_delta_and_usage():
    body = (
        'data: {"choices": [{"delta": {"reasoning_content": "想"}}]}\n'
        'data: {"choices": [{"delta": {"content": "答"}}]}\n'
        'data: {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 5, '
        '"prompt_tokens_details": {"cached_tokens": 40}}}\n'
        "data: [DONE]\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body.encode(), headers={"Content-Type": "text/event-stream"}
        )

    provider = _mock(OpenAIProvider(api_key="k", model="m"), handler)
    try:
        reasoning: list[str] = []
        final = None
        async for chunk in provider.stream([{"role": "user", "content": "hi"}]):
            if chunk.reasoning_delta:
                reasoning.append(chunk.reasoning_delta)
            if chunk.message is not None:
                final = chunk.message
        assert reasoning == ["想"]
        assert final is not None
        assert final["content"] == "答"
        assert extract_reasoning(final["extensions"])[0] == "想"
        assert final["extensions"]["usage"]["cache_hit_tokens"] == 40
        assert final["extensions"]["usage"]["cache_miss_tokens"] == 60
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_anthropic_stream_surfaces_thinking_and_cache_usage():
    body = (
        "event: message_start\n"
        'data: {"message": {"usage": {"input_tokens": 50, "cache_read_input_tokens": 900}}}\n'
        "event: content_block_start\n"
        'data: {"content_block": {"type": "thinking", "thinking": "想"}}\n'
        "event: content_block_delta\n"
        'data: {"delta": {"type": "thinking_delta", "thinking": "完"}}\n'
        "event: content_block_delta\n"
        'data: {"delta": {"type": "signature_delta", "signature": "sig-9"}}\n'
        "event: content_block_stop\n"
        "data: {}\n"
        "event: content_block_start\n"
        'data: {"content_block": {"type": "text", "text": ""}}\n'
        "event: content_block_delta\n"
        'data: {"delta": {"type": "text_delta", "text": "答"}}\n'
        "event: content_block_stop\n"
        "data: {}\n"
        "event: message_delta\n"
        'data: {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20}}\n'
        "event: message_stop\n"
        'data: {"type": "message_stop"}\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body.encode(), headers={"Content-Type": "text/event-stream"}
        )

    provider = _mock(AnthropicProvider(api_key="k", model="claude"), handler)
    try:
        reasoning: list[str] = []
        final = None
        async for chunk in provider.stream([{"role": "user", "content": "hi"}]):
            if chunk.reasoning_delta:
                reasoning.append(chunk.reasoning_delta)
            if chunk.message is not None:
                final = chunk.message
        assert reasoning == ["想", "完"]
        assert final is not None
        assert final["content"] == "答"
        # 流式的签名也要拼成可回传的块（thinking 文本按块累积，不混进别的块）
        assert final["extensions"]["anthropic"]["thinking_blocks"] == [
            {"type": "thinking", "thinking": "想完", "signature": "sig-9"}
        ]
        assert extract_reasoning(final["extensions"])[0] == "想完"
        usage = final["extensions"]["usage"]
        assert usage["cache_hit_tokens"] == 900
        assert usage["cache_miss_tokens"] == 50
        assert usage["input_tokens"] == 950
        assert usage["output_tokens"] == 20
    finally:
        await provider.close()


def test_anthropic_redacted_thinking_is_kept_as_block():
    message = AnthropicProvider._parse_response(
        {
            "content": [
                {"type": "redacted_thinking", "data": "encrypted"},
                {"type": "text", "text": "答案"},
            ]
        }
    )

    assert extract_reasoning(message["extensions"]) == (None, "encrypted")
    assert message["extensions"]["anthropic"]["thinking_blocks"] == [
        {"type": "redacted_thinking", "data": "encrypted"}
    ]


# ── 3. 回放落点 ────────────────────────────────────────────────────


def test_deepseek_replays_reasoning_only_when_tools_present():
    provider = DeepSeekOfficalProvider(api_key="k", model="deepseek-reasoner")

    with_tools = provider._build_payload(_DEEPSEEK_REASONING_HISTORY, _TOOLS, stream=False)
    without_tools = provider._build_payload(_DEEPSEEK_REASONING_HISTORY, None, stream=False)

    assert with_tools["messages"][1]["reasoning_content"] == "上一轮的思考"
    # 不带 tools 时官方会忽略该字段，那就不发
    assert "reasoning_content" not in without_tools["messages"][1]


def test_deepseek_replay_reads_legacy_namespace_too():
    provider = DeepSeekOfficalProvider(api_key="k", model="deepseek-reasoner")
    history = [
        {"role": "user", "content": "问"},
        {
            "role": "assistant",
            "content": "答",
            # DeepSeek provider 自己写的历史落点
            "extensions": {"deepseek": {"reasoning_content": "旧的写法"}},
        },
    ]

    payload = provider._build_payload(history, _TOOLS, stream=False)

    assert payload["messages"][1]["reasoning_content"] == "旧的写法"


def test_deepseek_replay_can_be_switched_off(monkeypatch):
    provider = DeepSeekOfficalProvider(api_key="k", model="deepseek-reasoner")
    monkeypatch.setenv(ENV_REASONING_REPLAY, "off")

    payload = provider._build_payload(_DEEPSEEK_REASONING_HISTORY, _TOOLS, stream=False)

    assert "reasoning_content" not in payload["messages"][1]


def test_anthropic_echoes_signed_thinking_blocks_before_tool_use():
    provider = AnthropicProvider(api_key="k", model="claude")
    history = [
        {"role": "user", "content": "问"},
        {
            "role": "assistant",
            "content": "答",
            "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": "t", "arguments": "{}"}}
            ],
            "extensions": {
                "anthropic": {
                    "thinking_blocks": [
                        {"type": "thinking", "thinking": "想想", "signature": "sig-1"},
                        {"type": "redacted_thinking", "data": "encrypted"},
                    ]
                }
            },
        },
    ]

    _, converted = provider._convert_messages(history)
    blocks = converted[1]["content"]

    # 思考块必须在 text / tool_use 之前，且原样（含签名）
    assert [block["type"] for block in blocks] == [
        "thinking",
        "redacted_thinking",
        "text",
        "tool_use",
    ]
    assert blocks[0]["signature"] == "sig-1"


def test_anthropic_drops_unsigned_thinking_blocks():
    """缺签名的思考块回传会被 API 拒绝，宁可丢掉也不能污染整段会话。"""
    provider = AnthropicProvider(api_key="k", model="claude")
    history = [
        {
            "role": "assistant",
            "content": "答",
            "extensions": {"anthropic": {"thinking_blocks": [{"type": "thinking", "thinking": "想想"}]}},
        }
    ]

    _, converted = provider._convert_messages(history)

    assert [block["type"] for block in converted[0]["content"]] == ["text"]


def test_anthropic_thinking_replay_can_be_switched_off(monkeypatch):
    provider = AnthropicProvider(api_key="k", model="claude")
    monkeypatch.setenv(ENV_REASONING_REPLAY, "off")
    history = [
        {
            "role": "assistant",
            "content": "答",
            "extensions": {
                "anthropic": {
                    "thinking_blocks": [{"type": "thinking", "thinking": "想想", "signature": "sig-1"}]
                }
            },
        }
    ]

    _, converted = provider._convert_messages(history)

    assert [block["type"] for block in converted[0]["content"]] == ["text"]


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (DeepSeekOfficalProvider(api_key="k", model="deepseek-reasoner"), "when_tools"),
        (AnthropicProvider(api_key="k", model="claude"), "always"),
        (OpenAIProvider(api_key="k", model="m"), "never"),
    ],
)
def test_provider_declares_its_reasoning_replay_capability(provider, expected):
    assert provider.reasoning_replay_policy == expected


def test_native_vision_wrapper_forwards_replay_capability():
    """包装器必须如实上报真正发请求的 provider 的能力，否则回放方会按错规则拼请求体。"""
    from unittest.mock import Mock

    from neobot_chat.providers.native_vision import NativeVisionFallbackProvider

    wrapper = NativeVisionFallbackProvider(
        AnthropicProvider(api_key="k", model="claude"),
        OpenAIProvider(api_key="k", model="m"),
        logger=Mock(),
    )

    assert wrapper.reasoning_replay_policy == "always"
