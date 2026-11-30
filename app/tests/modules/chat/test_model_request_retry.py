import httpx
import pytest

from neobot_chat.providers.deepseek_offical import DeepSeekOfficalProvider
from neobot_chat.providers.openai import OpenAIProvider
from neobot_chat.schema.exceptions import ProviderError


@pytest.mark.parametrize("provider_type", [OpenAIProvider, DeepSeekOfficalProvider])
@pytest.mark.parametrize(
    ("responses", "error"),
    [
        ([429, [], "ok"], None),
        ([503, 429, []], ProviderError),
        ([[], [], []], ProviderError),
        ([429, 429, 429], "429"),
        ([[], 401], "401"),
    ],
)
async def test_chat_attempt_budget(provider_type, responses, error):
    calls = []

    def handle(request):
        step = responses[len(calls)]
        calls.append(step)
        if isinstance(step, int):
            return httpx.Response(step, json={"error": {"message": "request rejected"}})
        choices = [{"message": {"role": "assistant", "content": "ok"}}] if step == "ok" else step
        return httpx.Response(200, json={"choices": choices})

    provider = provider_type(api_key="test-key", model="test-model")
    async with httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle)) as client:
        provider._client = client
        messages = [{"role": "user", "content": "hello"}]
        if error is None:
            assert (await provider.chat(messages))["content"] == "ok"
        elif error is ProviderError:
            with pytest.raises(ProviderError, match="choices"):
                await provider.chat(messages)
        else:
            with pytest.raises((ProviderError, httpx.HTTPStatusError), match=error):
                await provider.chat(messages)
    assert calls == responses


async def test_stream_retries_429_then_accepts_usage_only_frame():
    statuses = []

    def handle(request):
        if not statuses:
            statuses.append(429)
            return httpx.Response(429)
        statuses.append(200)
        return httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            'data: {"choices":[],"usage":{"completion_tokens":1}}\n\ndata: [DONE]\n\n',
        )

    provider = OpenAIProvider(api_key="test-key", model="test-model")
    async with httpx.AsyncClient(base_url="https://example.com", transport=httpx.MockTransport(handle)) as client:
        provider._client = client
        chunks = [chunk async for chunk in provider.stream([{"role": "user", "content": "hello"}])]
    assert "".join(chunk.delta or "" for chunk in chunks) == "ok"
    assert statuses == [429, 200]
