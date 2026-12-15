"""TTS 走 Magpie 托管时跳过硅基流动专用音色上传。"""

from __future__ import annotations

from types import SimpleNamespace

from neobot_app.audio.tts import TTSService
from neobot_app.config.schemas.bot import TTS as TTSConfig


def _model(base_url: str, provider: str = "magpie"):
    return SimpleNamespace(
        base_url=base_url,
        api_key="gw-key",
        provider_name=provider,
        model_name="openai/tts-1",
        use_system_proxy=False,
        settings=SimpleNamespace(timeout_seconds=5.0),
    )


async def test_magpie_tts_skips_siliconflow_voice_upload(tmp_path, monkeypatch) -> None:
    model = _model("http://127.0.0.1:9983/v1")
    monkeypatch.setattr("neobot_app.audio.tts.DATA_DIR", tmp_path)
    config = TTSConfig(enabled=True)
    config.reference_voice.enabled = True
    service = TTSService(config, model_name="tts_model", model=model)
    try:
        result = await service.initialize()
    finally:
        await service.close()

    assert result.skipped is True
    assert result.uploaded is False
    assert result.reason == "magpie gateway manages voices"
    assert result.voice_name == "openai/tts-1"
    # 不指定音色，交给上游默认
    assert service.active_voice == ""


async def test_native_tts_keeps_reference_upload_path(tmp_path, monkeypatch) -> None:
    model = _model("https://api.siliconflow.cn/v1", provider="SiliconFlow")
    monkeypatch.setattr("neobot_app.audio.tts.DATA_DIR", tmp_path)
    config = TTSConfig(enabled=True)
    config.reference_voice.enabled = False
    service = TTSService(config, model_name="tts_model", model=model)
    try:
        result = await service.initialize()
    finally:
        await service.close()

    assert result.reason == "reference voice upload disabled"
