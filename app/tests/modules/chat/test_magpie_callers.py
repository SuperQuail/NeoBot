"""Magpie 调用方上下文与请求头改写测试。"""
from __future__ import annotations

import asyncio

import httpx

from neobot_chat.magpie_callers import (
    MagpieCallerAuth,
    apply_magpie_caller,
    current_magpie_caller,
    magpie_caller,
)


def test_apply_magpie_caller_only_expands_base_marker() -> None:
    assert apply_magpie_caller("magpie-neobot") == "magpie-neobot"
    with magpie_caller("group"):
        assert current_magpie_caller() == "group"
        assert apply_magpie_caller("magpie-neobot") == "magpie-neobot-group"
        assert apply_magpie_caller("sk-magpie-key-real") == "sk-magpie-key-real"
        with magpie_caller("Bad Name!"):
            assert current_magpie_caller() is None
            assert apply_magpie_caller("magpie-neobot") == "magpie-neobot"
    assert current_magpie_caller() is None


def test_auth_rewrites_bearer_and_x_api_key_per_request() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.headers.get("authorization", ""),
                request.headers.get("x-api-key", ""),
            )
        )
        return httpx.Response(200, json={"ok": True})

    async def exercise() -> None:
        client = httpx.AsyncClient(
            headers={
                "Authorization": "Bearer magpie-neobot",
                "x-api-key": "magpie-neobot",
            },
            auth=MagpieCallerAuth("magpie-neobot"),
            transport=httpx.MockTransport(handler),
        )
        async with client:
            await client.get("http://127.0.0.1:9983/v1/models")
            with magpie_caller("archive"):
                await client.get("http://127.0.0.1:9983/v1/models")
            await client.get("http://127.0.0.1:9983/v1/models")

    asyncio.run(exercise())
    assert seen == [
        ("Bearer magpie-neobot", "magpie-neobot"),
        ("Bearer magpie-neobot-archive", "magpie-neobot-archive"),
        ("Bearer magpie-neobot", "magpie-neobot"),
    ]


def test_compact_and_archive_compaction_use_distinct_callers() -> None:
    from neobot_app.runtime.compact import compact_archive_record, request_compact

    class Provider:
        def __init__(self) -> None:
            self.callers: list[str | None] = []

        async def chat(self, messages):
            self.callers.append(current_magpie_caller())
            return {"content": "这是一段足够长的压缩摘要内容用于验证调用方"}

    async def exercise() -> None:
        provider = Provider()
        await request_compact(provider, transcript="x" * 100)
        candidate = await compact_archive_record(
            provider,
            "档案内容" * 100,
            target_chars=80,
            table_name="user_profile",
            key="12345",
        )
        assert candidate
        assert provider.callers == ["compact", "archive"]

    asyncio.run(exercise())


def test_auth_does_not_touch_real_provider_key() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={})

    async def exercise() -> None:
        client = httpx.AsyncClient(
            headers={"Authorization": "Bearer sk-real-key"},
            auth=MagpieCallerAuth("sk-real-key"),
            transport=httpx.MockTransport(handler),
        )
        async with client:
            with magpie_caller("group"):
                await client.get("https://example.com/v1/models")

    asyncio.run(exercise())
    assert seen == ["Bearer sk-real-key"]
