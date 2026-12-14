"""Magpie 多模态路由：生图/语音走网关原生端点。"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from neobot_app.magpie import media


def _model(**overrides):
    base = {
        "base_url": "http://127.0.0.1:9983/v1",
        "provider_name": "magpie",
        "model_name": "gpt-image-1",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://127.0.0.1:9983/v1", transport=httpx.MockTransport(handler)
    )


def test_magpie_detection_by_gateway_or_provider() -> None:
    assert media.is_magpie_model(_model()) is True
    assert media.is_magpie_model(_model(provider_name="OpenAI")) is True
    assert (
        media.is_magpie_model(
            _model(base_url="https://api.openai.com/v1", provider_name="OpenAI")
        )
        is False
    )


async def test_native_model_keeps_original_path() -> None:
    async with httpx.AsyncClient(base_url="https://api.openai.com/v1") as client:
        path = await media.native_path(
            client,
            _model(provider_name="OpenAI", base_url="https://api.openai.com/v1"),
            "images/generations",
        )
    assert path == "images/generations"


async def test_magpie_image_path_uses_upstream_provider() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200, json={"data": [{"id": "gpt-image-1", "owned_by": "openai"}]}
        )

    async with _client(handler) as client:
        path = await media.native_path(client, _model(), "images/generations")
        # 目录结果有缓存：第二次不再请求
        again = await media.native_path(client, _model(), "images/edits")

    assert path == "/magpie/native/openai/images/generations"
    assert again == "/magpie/native/openai/images/edits"
    assert calls == ["http://127.0.0.1:9983/v1/models"]


async def test_magpie_image_path_rejects_unknown_model() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    async with _client(handler) as client:
        with pytest.raises(RuntimeError, match="找不到模型"):
            await media.native_path(client, _model(model_name="ghost"), "images/generations")


@pytest.mark.asyncio
async def test_tts_magpie_skips_voice_upload(tmp_path, monkeypatch) -> None:
    """网关托管 TTS：音色由上游决定，不再走 /audio/voice 上传。"""
    import neobot_app.audio.tts as tts_module
    from neobot_app.audio.tts import TTSService
    from neobot_app.config.schemas.bot_parts.tts import TTS, TTSReferenceVoice

    model = SimpleNamespace(
        model_name="tts-1",
        base_url="http://127.0.0.1:9983/v1",
        api_key="magpie-neobot",
        provider_name="magpie",
        use_system_proxy=False,
        settings=SimpleNamespace(timeout_seconds=5.0),
    )
    monkeypatch.setattr(tts_module, "get_registered_model", lambda name: model)

    config = TTS(
        enabled=True,
        output_dir=str(tmp_path),
        reference_voice=TTSReferenceVoice(enabled=True),
    )
    service = TTSService(config, model_name="tts_model")
    try:
        result = await service.initialize()
        assert result.skipped is True
        assert result.voice_name == "tts-1"
        assert "magpie" in (result.reason or "").casefold()
        assert service.active_voice == ""  # 不指定音色，交由上游默认
    finally:
        await service.close()
