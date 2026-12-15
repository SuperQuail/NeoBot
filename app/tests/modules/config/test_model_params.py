"""spec(4) Part B：模型可选参数目录（目录 / scope / 下发规则）。

覆盖后端侧：
- 参数目录与基础四参数（A17）
- scope 过滤（归一化 provider / model_type，A18）
- 非默认值即下发、默认值不下发（enabled_params 门禁已随 Magpie 托管删除）
- 生图模型 image_api 默认走 auto
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import loguru
import pytest

from neobot_app.config.loader.manager import Config
from neobot_app.config.model_params import (
    BASE_PARAM_NAMES,
    MODEL_PARAM_CATALOG,
    applicable_catalog,
    apply_model_param_catalog,
    catalog_entry,
    catalog_names,
    optional_settings_payload,
    optional_value_is_default,
)
from neobot_app.config.schemas.bot import (
    BotConfig,
    ModelSettings,
    normalize_model_type,
)
from neobot_chat import get_model_registry
from neobot_chat.providers import OpenAIProvider

_OPENAI_ENV = {
    "OpenAI_URL": "https://api.openai.com/v1",
    "OpenAI_APIKey": "sk-openai-test",
}
_DEEPSEEK_ENV = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}


@pytest.fixture(autouse=True)
def _clean_registry():
    get_model_registry().clear()
    yield
    get_model_registry().clear()


@pytest.fixture()
def loguru_messages():
    """收集 loguru 输出（pytest 的 caplog 抓不到 loguru）。"""
    records: list[str] = []
    sink_id = loguru.logger.add(lambda message: records.append(message), format="{message}")
    try:
        yield records
    finally:
        loguru.logger.remove(sink_id)


def _write_config(tmp_path: Path, models_body: str) -> Path:
    path = tmp_path / "bot.toml"
    path.write_text("[bot]\naccount = 10001\n\n[chat]\n\n" + models_body, encoding="utf-8")
    return path


def _model_block(
    key: str,
    *,
    provider: str = "OpenAI",
    settings_body: str = "",
    model_type: str = "chat",
) -> str:
    return (
        "[[models.registry]]\n"
        f'model_ref = "{key}"\n'
        f'model_type = "{model_type}"\n'
        f'display_name = "测试模型 {key}"\n'
        f'provider = "{provider}"\n'
        'model_name = "test-model-1"\n'
        "[models.registry.settings]\n" + settings_body
    )


def _chat_assignments(key: str = "chat-a") -> str:
    return (
        "[models.assignments]\n"
        f'primary_chat_model = "{key}"\n'
        f'agent_model_1 = "{key}"\n'
        f'agent_model_2 = "{key}"\n'
        f'agent_model_3 = "{key}"\n'
    )

_IMAGE_ASSIGNMENTS = (
    "[agent.creator]\nenabled = true\n"
    "[models.assignments]\ncreator_image_models = [\"img-a\"]\n"
)


def _registered(key: str) -> Any:
    registered = get_model_registry().get(key)
    assert registered is not None, f"模型 {key} 未注册"
    return registered


# ----------------------------------------------------------------------
# A17 / A18：参数目录与 scope
# ----------------------------------------------------------------------

def test_catalog_base_params_are_exactly_four() -> None:
    """A17：基础区恰为 temperature / max_output_tokens / timeout_seconds / top_p。"""
    assert list(BASE_PARAM_NAMES) == [
        "temperature",
        "max_output_tokens",
        "timeout_seconds",
        "top_p",
    ]


def test_catalog_entries_group_type_default_and_scope() -> None:
    """目录项包含 name/group/label/description/type/default/options/scope。"""
    entries = {str(item["name"]): item for item in MODEL_PARAM_CATALOG}
    assert set(entries) == set(catalog_names())
    for item in MODEL_PARAM_CATALOG:
        assert item["group"] in {"openai", "image"}
        assert item["label"]
        assert item["type"] in {"float", "int", "str", "bool"}
        assert "description" in item and "default" in item and "options" in item

    penalty = entries["frequency_penalty"]
    assert penalty["group"] == "openai"
    assert penalty["scope"] == {"providers": ["openai", "deepseek"]}
    assert penalty["type"] == "float"

    image_api = entries["image_api"]
    assert image_api["group"] == "image"
    assert image_api["scope"] == {"model_types": ["image"]}
    assert image_api["options"] == ["auto", "edits", "generations"]

    # 已随 Magpie 托管删除的参数不再出现在目录里
    for removed in (
        "deepseek_thinking_mode",
        "deepseek_reasoning_effort",
        "deepseek_random_thinking_probability",
        "enabled_params",
        "extra_body",
    ):
        assert removed not in entries

    # 目录项与 schema 字段默认值一致（改 schema 默认值不会让目录漂移）
    schema_fields = ModelSettings.__dataclass_fields__
    for name, item in entries.items():
        assert item["default"] == schema_fields[name].default


def test_scope_filtering_normalizes_provider_and_model_type() -> None:
    """A18：候选按 scope 过滤，且 provider / model_type 一律走归一化值。"""
    image_names = {
        item["name"] for item in applicable_catalog(provider="DeepSeek", model_type="image")
    }
    assert "image_api" in image_names

    tts_names = {item["name"] for item in applicable_catalog(provider="DeepSeek", model_type="tts")}
    assert "frequency_penalty" in tts_names
    assert "image_api" not in tts_names

    # 归一化：DeepSeek / deepseek-offical / deepseek_official 命中同一条 scope
    for provider in ("DeepSeek", "deepseek", "deepseek-offical", "deepseek_official"):
        names = {item["name"] for item in applicable_catalog(provider=provider, model_type="chat")}
        assert "frequency_penalty" in names, provider

    # Anthropic 不接受频率 / 存在惩罚（spec 2.4），因此不出现在候选里
    anthropic_names = {
        item["name"] for item in applicable_catalog(provider="Anthropic", model_type="chat")
    }
    assert "frequency_penalty" not in anthropic_names
    assert "presence_penalty" not in anthropic_names

    # 自定义 model_type（非 image/chat/tts）只显示「全适用」参数
    custom_names = {
        item["name"] for item in applicable_catalog(provider="OpenAI", model_type="MyType")
    }
    assert custom_names == {"frequency_penalty", "presence_penalty"}
    assert normalize_model_type("MyType") == "mytype"


def test_optional_value_is_default_compares_against_schema_defaults() -> None:
    """默认值判定：与 schema 默认值相等即视为「没配置」。"""
    assert optional_value_is_default("frequency_penalty", 0.0) is True
    assert optional_value_is_default("frequency_penalty", 0.5) is False
    assert optional_value_is_default("image_api", "auto") is True
    assert optional_value_is_default("image_api", "edits") is False
    # 目录外的名字一律按「不是默认值」处理（是否真的使用由调用方决定）
    assert optional_value_is_default("no_such_param", 0) is False


def test_optional_settings_payload_keeps_only_non_default_values() -> None:
    settings = ModelSettings(frequency_penalty=0.5, presence_penalty=0.0, image_api="edits")
    payload = optional_settings_payload(
        settings, catalog_names() + ("no_such_param",)
    )
    assert payload == {"frequency_penalty": 0.5, "image_api": "edits"}
    assert catalog_entry("no_such_param") is None


# ----------------------------------------------------------------------
# 共享后处理器（两条渲染路径都过它）
# ----------------------------------------------------------------------

def test_apply_model_param_catalog_hides_optionals_and_injects_pseudo() -> None:
    """后处理器：目录内字段置 hidden，settings 组末尾注入 model_params 伪字段。"""
    from neobot_app.builtin_plugins.dashboard.config_manager import describe_dataclass

    fields = apply_model_param_catalog(describe_dataclass(BotConfig, None))
    models_group = next(item for item in fields if item["name"] == "models")
    registry_group = next(item for item in models_group["fields"] if item["name"] == "registry")
    settings_group = next(
        item for item in registry_group["item_fields"] if item["name"] == "settings"
    )

    hidden = {item["name"] for item in settings_group["fields"] if item.get("hidden")}
    assert hidden == set(catalog_names())

    pseudo = settings_group["fields"][-1]
    assert pseudo["kind"] == "model_params"
    assert pseudo["name"] == "params"
    assert pseudo["path"][-1] == "params"
    assert pseudo["base_param_names"] == list(BASE_PARAM_NAMES)
    assert {item["name"] for item in pseudo["catalog"]} == set(catalog_names())
    assert pseudo["value"] == {"values": {}}
    # 旧的启用清单 / 自定义请求体载荷不再出现在伪字段里
    assert "enabled_params" not in pseudo
    assert "extra_body" not in pseudo


# ----------------------------------------------------------------------
# 下发规则：非默认值即下发
# ----------------------------------------------------------------------

def test_default_optional_params_never_reach_runtime_settings(tmp_path, monkeypatch) -> None:
    """默认值不下发（沿用供应商默认），配置里的值原样保留。"""
    for key, value in _OPENAI_ENV.items():
        monkeypatch.setenv(key, value)
    body = (
        _model_block(
            "chat-a",
            settings_body=(
                "temperature = 0.7\n"
                "max_output_tokens = 4096\n"
                "top_p = 0.9\n"
                "frequency_penalty = 0.0\n"
                "presence_penalty = 0.0\n"
            ),
        )
        + _chat_assignments()
    )
    Config.load(_write_config(tmp_path, body), BotConfig)

    settings = _registered("chat-a").settings
    assert settings.temperature == 0.7
    assert settings.max_output_tokens == 4096
    assert settings.top_p == 0.9
    # 等于 schema 默认值：不下发
    assert settings.frequency_penalty is None
    assert settings.presence_penalty is None

    provider = _registered("chat-a").create_provider()
    assert isinstance(provider, OpenAIProvider)
    payload = provider._build_payload([{"role": "user", "content": "hi"}], None, stream=False)
    assert "frequency_penalty" not in payload
    assert "presence_penalty" not in payload

    raw = (tmp_path / "bot.toml").read_text(encoding="utf-8")
    assert "frequency_penalty = 0.0" in raw, "默认值也必须原地保留在配置文件里"


def test_non_default_optional_params_reach_runtime_settings(tmp_path, monkeypatch) -> None:
    """非默认值即下发：不再需要 enabled_params 门禁。"""
    for key, value in _OPENAI_ENV.items():
        monkeypatch.setenv(key, value)
    body = (
        _model_block(
            "chat-a",
            settings_body="frequency_penalty = 0.5\npresence_penalty = 0.25\n",
        )
        + _chat_assignments()
    )
    Config.load(_write_config(tmp_path, body), BotConfig)

    settings = _registered("chat-a").settings
    assert settings.frequency_penalty == 0.5
    assert settings.presence_penalty == 0.25
    provider = _registered("chat-a").create_provider()
    assert isinstance(provider, OpenAIProvider)
    payload = provider._build_payload([{"role": "user", "content": "hi"}], None, stream=False)
    assert payload["frequency_penalty"] == 0.5
    assert payload["presence_penalty"] == 0.25


def test_scope_mismatch_is_ignored_at_runtime(tmp_path, monkeypatch, loguru_messages) -> None:
    """chat 模型上的 image_api 不适用：忽略并告警，回落 auto。"""
    for key, value in _OPENAI_ENV.items():
        monkeypatch.setenv(key, value)
    body = (
        _model_block("chat-a", settings_body='image_api = "generations"\n')
        + _chat_assignments()
    )
    Config.load(_write_config(tmp_path, body), BotConfig)

    assert _registered("chat-a").settings.image_api == "auto"
    assert any("不适用于" in message for message in loguru_messages), loguru_messages


def test_retired_settings_keys_are_not_accepted(tmp_path, monkeypatch) -> None:
    """旧键（enabled_params / extra_body / DeepSeek 思考参数）在 schema 里已不存在。"""
    for key, value in _DEEPSEEK_ENV.items():
        monkeypatch.setenv(key, value)
    body = (
        _model_block(
            "chat-a",
            provider="DeepSeek",
            settings_body=(
                'enabled_params = ["frequency_penalty"]\n'
                'extra_body = { top_k = 40 }\n'
                'deepseek_thinking_mode = "enabled"\n'
            ),
        )
        + _chat_assignments()
    )
    Config.load(_write_config(tmp_path, body), BotConfig)

    settings_config = Config.load(_write_config(tmp_path, body), BotConfig).models.by_ref()["chat-a"].settings
    for removed in (
        "enabled_params",
        "extra_body",
        "deepseek_thinking_mode",
        "deepseek_reasoning_effort",
        "deepseek_random_thinking_probability",
    ):
        assert not hasattr(settings_config, removed), removed
    # 旧键不再合成内部 body，运行时 settings 也没有 extra_body 通道
    assert not (_registered("chat-a").settings.extra_body or {})


# ----------------------------------------------------------------------
# 生图模型
# ----------------------------------------------------------------------

def test_image_api_defaults_to_auto_for_image_models(tmp_path, monkeypatch) -> None:
    """生图模型未配置 image_api 时走 auto（默认值不下发）。"""
    for key, value in _DEEPSEEK_ENV.items():
        monkeypatch.setenv(key, value)
    body = _model_block("img-a", provider="DeepSeek", model_type="image") + _IMAGE_ASSIGNMENTS
    Config.load(_write_config(tmp_path, body), BotConfig)

    assert _registered("img-a").settings.image_api == "auto"


def test_image_api_non_default_value_reaches_runtime(tmp_path, monkeypatch) -> None:
    """生图模型改成非默认值即生效。"""
    for key, value in _DEEPSEEK_ENV.items():
        monkeypatch.setenv(key, value)
    body = (
        _model_block(
            "img-a",
            provider="DeepSeek",
            model_type="image",
            settings_body='image_api = "generations"\n',
        )
        + _IMAGE_ASSIGNMENTS
    )
    Config.load(_write_config(tmp_path, body), BotConfig)
    assert _registered("img-a").settings.image_api == "generations"
