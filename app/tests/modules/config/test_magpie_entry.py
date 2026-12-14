"""「是否 Magpie 条目」单一判据、``@magpie:<caller>`` 解析与「magpie 模型不记账」。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from neobot_app.magpie import catalog, credentials, entry
from neobot_app.magpie.manager import MagpieManager


@pytest.fixture(autouse=True)
def _reset_manager():
    catalog.register_manager(None)
    yield
    catalog.register_manager(None)


# ── is_magpie_entry：单一真相源 ─────────────────────────────────────────────


def test_provider_criterion_normalizes_case_and_space() -> None:
    assert entry.is_magpie_entry({"provider": "magpie"}) is True
    assert entry.is_magpie_entry({"provider": "  Magpie "}) is True
    assert entry.is_magpie_entry(SimpleNamespace(provider_name="MAGPIE")) is True
    assert entry.is_magpie_entry({"provider": "DeepSeek"}) is False


def test_api_key_marker_criterion() -> None:
    assert entry.is_magpie_entry({"provider": "OpenAI", "api_key": "@magpie"}) is True
    assert entry.is_magpie_entry({"provider": "OpenAI", "api_key": "@magpie:bili"}) is True
    assert entry.is_magpie_entry({"provider": "OpenAI", "apiKey": " @magpie "}) is True
    assert entry.is_magpie_entry({"provider": "OpenAI", "api_key": "sk-real"}) is False


def test_base_url_criterion_only_for_loopback_gateway_port() -> None:
    assert entry.is_magpie_entry({"base_url": "http://127.0.0.1:9983/v1"}) is True
    assert entry.is_magpie_entry({"base_url": "http://localhost:9983/v1"}) is True
    # 回环但不是网关端口 / 网关端口但不是回环：都不算
    assert entry.is_magpie_entry({"base_url": "http://127.0.0.1:8080/v1"}) is False
    assert entry.is_magpie_entry({"base_url": "https://api.openai.com/v1"}) is False


def test_explicit_fields_fill_in_missing_entry_fields() -> None:
    """配置条目没有 base_url/api_key：凭据在平台环境里，由调用方补进来。"""
    definition = SimpleNamespace(provider="OpencodeGo", model_name="gpt-4o")
    assert entry.is_magpie_entry(definition) is False
    assert (
        entry.is_magpie_entry(definition, base_url="http://127.0.0.1:9983/v1") is True
    )


def test_provider_instance_unwraps_native_vision_wrapper() -> None:
    inner = SimpleNamespace(base_url="http://127.0.0.1:9983/v1", api_key="magpie-neobot")
    wrapper = SimpleNamespace(_primary=inner, base_url="")
    assert entry.is_magpie_provider(wrapper) is True
    assert entry.is_magpie_provider(SimpleNamespace(base_url="https://api.deepseek.com", _primary=None)) is False


def test_media_uses_the_same_criterion() -> None:
    from neobot_app.magpie import media

    assert media.is_magpie_model(SimpleNamespace(base_url="http://127.0.0.1:9983/v1", provider_name="OpenAI"))
    assert media.is_magpie_model(SimpleNamespace(base_url="http://127.0.0.1:9983/v1", api_key="@magpie:bili"))
    assert not media.is_magpie_model(
        SimpleNamespace(base_url="https://api.openai.com/v1", provider_name="OpenAI")
    )


# ── @magpie:<caller> 标记 ───────────────────────────────────────────────────


def test_marker_parsing_returns_caller_name() -> None:
    assert entry.magpie_caller("@magpie") == ""
    assert entry.magpie_caller("  @MAGPIE  ") == ""
    assert entry.magpie_caller("@magpie:neobot-bili") == "neobot-bili"
    assert entry.magpie_caller("@magpie: neobot-bili ") == "neobot-bili"
    assert entry.magpie_caller("@magpiex") is None
    assert entry.magpie_caller("sk-real") is None
    assert entry.magpie_caller(None) is None


def test_marker_predicate_accepts_caller_form() -> None:
    assert entry.is_magpie_marker("@magpie") is True
    assert entry.is_magpie_marker("@magpie:bili") is True
    assert entry.is_magpie_marker("@magnet") is False


def test_resolve_gateway_credentials_uses_caller_key() -> None:
    gateway = "http://127.0.0.1:9983/v1"
    seen: list[str] = []

    def lookup(name: str) -> str:
        seen.append(name)
        return "sk-magpie-key-bili" if name == "bili" else ""

    base_url, api_key = credentials.resolve_gateway_credentials(
        api_key="@magpie:bili",
        base_url=gateway,
        gateway_url=gateway,
        gateway_key="magpie-neobot",
        caller_key_lookup=lookup,
    )
    assert (base_url, api_key) == (gateway, "sk-magpie-key-bili")
    assert seen == ["bili"]


def test_resolve_gateway_credentials_falls_back_to_default_key() -> None:
    gateway = "http://127.0.0.1:9983/v1"
    base_url, api_key = credentials.resolve_gateway_credentials(
        api_key="@magpie:ghost",
        base_url=gateway,
        gateway_url=gateway,
        gateway_key="magpie-neobot",
        caller_key_lookup=lambda _name: "",
    )
    assert (base_url, api_key) == (gateway, "magpie-neobot")
    # 没有 lookup（例如网关管理器尚未就绪）同样回退默认 key
    assert credentials.resolve_gateway_credentials(
        api_key="@magpie:ghost",
        base_url=gateway,
        gateway_url=gateway,
        gateway_key="magpie-neobot",
    ) == (gateway, "magpie-neobot")


def test_resolve_gateway_credentials_still_rejects_foreign_host_with_caller_mark() -> None:
    with pytest.raises(credentials.MagpieCredentialError):
        credentials.resolve_gateway_credentials(
            api_key="@magpie:bili",
            base_url="https://evil.example/v1",
            gateway_url="http://127.0.0.1:9983/v1",
            gateway_key="magpie-neobot",
            caller_key_lookup=lambda _name: "sk-magpie-key-bili",
        )


def test_env_platform_config_resolves_caller_mark(monkeypatch) -> None:
    from neobot_app.config.schemas.env import EnvConfig

    gateway = "http://127.0.0.1:9983/v1"

    class _Manager:
        gateway_url = gateway
        gateway_key = "magpie-neobot"

        def caller_key(self, name: str) -> str:
            return "sk-magpie-key-tts" if name == "tts" else ""

    catalog.register_manager(_Manager())
    platform = EnvConfig.get_api_platform_config("magpie", api_key_mark="@magpie:tts")
    assert platform.url == gateway
    assert platform.api_key == "sk-magpie-key-tts"
    # 未知调用方回退默认网关 key
    assert EnvConfig.get_api_platform_config("magpie", api_key_mark="@magpie:ghost").api_key == "magpie-neobot"


# ── MagpieManager.caller_key：只读，不签发 ──────────────────────────────────


def _manager_with_keys(tmp_path: Path, keys: list[dict]) -> MagpieManager:
    manager = MagpieManager(tmp_path, web_port=9982)
    path = manager.caller_keys_paths()[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(keys), encoding="utf-8")
    return manager


def test_caller_key_reads_enabled_key_by_name(tmp_path) -> None:
    manager = _manager_with_keys(
        tmp_path,
        [
            {"id": "1", "name": "bili", "off": True, "secret": "sk-magpie-key-off"},
            {"id": "2", "name": "bili", "secret": "sk-magpie-key-bili"},
            {"id": "3", "name": "tts", "secret": "sk-magpie-key-tts"},
        ],
    )
    assert manager.caller_key("bili") == "sk-magpie-key-bili"
    assert manager.caller_key("TTS") == "sk-magpie-key-tts"
    assert manager.caller_key("ghost") == ""
    assert manager.caller_key("") == ""


def test_caller_key_missing_file_or_broken_json_returns_empty(tmp_path) -> None:
    manager = MagpieManager(tmp_path, web_port=9982)
    assert manager.caller_key("bili") == ""
    path = manager.caller_keys_paths()[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert manager.caller_key("bili") == ""
    # 读操作绝不产生副作用：文件还是坏的那份
    assert path.read_text(encoding="utf-8") == "{not json"


# ── 计费口径：magpie 模型不本地记账 ────────────────────────────────────────


class _RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def debug(self, message, **kwargs) -> None:
        self.records.append(("debug", str(message), kwargs))

    def info(self, message, **kwargs) -> None:
        self.records.append(("info", str(message), kwargs))

    def warning(self, message, **kwargs) -> None:
        self.records.append(("warning", str(message), kwargs))

    def error(self, message, **kwargs) -> None:
        self.records.append(("error", str(message), kwargs))

    def bind(self, **_kwargs):
        return self


@pytest.fixture()
def _registry_snapshot():
    from neobot_chat.models import model_registry

    saved = tuple(model_registry.items())
    yield model_registry
    model_registry.clear()
    for name, model in saved:
        model_registry.register(model, replace=True)


def _registered(model_ref: str, *, provider: str, base_url: str):
    from neobot_chat.models import ModelPricing, ModelSettings, RegisteredModel

    return RegisteredModel(
        model_ref=model_ref,
        display_name=model_ref,
        provider_name=provider,
        model_name="gateway-model",
        base_url=base_url,
        api_key="magpie-neobot" if provider == "magpie" else "sk-real",
        pricing=ModelPricing(),
        settings=ModelSettings(),
    )


async def test_magpie_model_skips_local_usage_record(_registry_snapshot) -> None:
    """经过 Magpie 路由的调用由网关记账：本地记账必须整条跳过，且留下 skip_reason。"""
    from neobot_app.statistics.tracker import UsageTracker

    _registry_snapshot.register(_registered("mp", provider="magpie", base_url="http://127.0.0.1:9983/v1"))
    calls: list[str] = []

    def session_factory():
        calls.append("session")
        raise AssertionError("magpie 模型不得写本地用量表")

    logger = _RecordingLogger()
    tracker = UsageTracker(session_factory, logger=logger)
    await tracker.record(
        module="bilibili",
        model_name="gateway-model",
        registered_key="mp",
        input_tokens=10,
        output_tokens=20,
    )
    assert calls == []
    skips = [fields for level, _msg, fields in logger.records if level == "debug"]
    assert any(fields.get("skip_reason") == "magpie" for fields in skips)


async def test_native_model_still_records_locally(_registry_snapshot) -> None:
    """非 magpie 模型行为不变：仍然尝试落库（这里用哨兵异常证明走到了落库路径）。"""
    from neobot_app.statistics.tracker import UsageTracker

    _registry_snapshot.register(
        _registered("native", provider="DeepSeek", base_url="https://api.deepseek.com")
    )

    def session_factory():
        raise RuntimeError("reached storage")

    tracker = UsageTracker(session_factory, logger=_RecordingLogger())
    with pytest.raises(RuntimeError, match="reached storage"):
        await tracker.record(
            module="bilibili",
            model_name="gateway-model",
            registered_key="native",
            input_tokens=1,
            output_tokens=1,
        )
