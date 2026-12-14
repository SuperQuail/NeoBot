"""0.11.4 -> 0.11.5：删除已被 Magpie 托管淘汰的模型思考 / 参数门禁配置。

两件事：
1. 旧 settings.deepseek_reasoning_effort 搬到顶层 reasoning_effort（判据与 0.8->0.9 一致）；
2. 无条件删除 deepseek_thinking_mode / deepseek_reasoning_effort /
   deepseek_random_thinking_probability / enabled_params / extra_body 五个 settings 键。
"""

from __future__ import annotations

from typing import Any

import pytest

from neobot_app.config.loader.manager import Config
from neobot_app.config.migrations import migrate_v114_to_v115
from neobot_app.config.schemas.bot import BotConfig
from neobot_chat import get_model_registry

_RETIRED_KEYS = (
    "deepseek_thinking_mode",
    "deepseek_reasoning_effort",
    "deepseek_random_thinking_probability",
    "enabled_params",
    "extra_body",
)

_DEEPSEEK_KEYS = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}


@pytest.fixture(autouse=True)
def _clean_registry():
    get_model_registry().clear()
    yield
    get_model_registry().clear()


def _entry(
    model_ref: str,
    *,
    provider: str = "DeepSeek",
    settings: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    model_type: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "model_ref": model_ref,
        "provider": provider,
        "model_name": "deepseek-flash",
    }
    if model_type is not None:
        entry["model_type"] = model_type
    if settings is not None:
        entry["settings"] = settings
    if reasoning_effort is not None:
        entry["reasoning_effort"] = reasoning_effort
    return entry


def _migrate(entry: dict[str, Any], *, version: str = "0.11.4") -> dict[str, Any]:
    new = migrate_v114_to_v115({"version": version, "models": {"registry": [entry]}})
    return new["models"]["registry"][0]


# ----------------------------------------------------------------------
# 搬运：旧 deepseek_reasoning_effort -> 顶层 reasoning_effort
# ----------------------------------------------------------------------


def test_moves_legacy_effort_to_top_level_and_deletes_key() -> None:
    migrated = _migrate(
        _entry("a", settings={"deepseek_reasoning_effort": "max", "temperature": 0.7})
    )
    assert migrated["reasoning_effort"] == "max"
    assert migrated["settings"] == {"temperature": 0.7}


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [("low", "high"), ("medium", "high"), ("high", "high"), ("xhigh", "max"), (" MAX ", "max")],
)
def test_legacy_values_use_frozen_normalization(legacy, expected) -> None:
    """沿用 0.8->0.9 的历史归并规则，否则升级时档位会突然变弱。"""
    migrated = _migrate(_entry("a", settings={"deepseek_reasoning_effort": legacy}))
    assert migrated["reasoning_effort"] == expected
    assert "deepseek_reasoning_effort" not in migrated["settings"]


@pytest.mark.parametrize("legacy", ["none", "minimal", "ultra", ""])
def test_invalid_legacy_values_are_not_moved(legacy) -> None:
    """none/minimal 在旧字段里本就无效：搬成 high 会制造「已关闭推理」的假象。"""
    migrated = _migrate(_entry("a", settings={"deepseek_reasoning_effort": legacy}))
    assert "reasoning_effort" not in migrated
    assert "deepseek_reasoning_effort" not in migrated["settings"]


def test_existing_top_level_value_is_not_overwritten() -> None:
    migrated = _migrate(
        _entry("a", settings={"deepseek_reasoning_effort": "max"}, reasoning_effort="low")
    )
    assert migrated["reasoning_effort"] == "low"
    assert "deepseek_reasoning_effort" not in migrated["settings"]


@pytest.mark.parametrize(
    "provider",
    ["OpenAI", "Anthropic", "SiliconFlow", "SiliconFlow-CN", "", "Azure-OpenAI", "Magpie"],
)
def test_non_deepseek_providers_are_not_moved(provider) -> None:
    """旧版程序给每个模型都写了 deepseek_reasoning_effort 默认值。

    迁移若只看字段存在，会给非 DeepSeek 条目凭空加一个会被真正下发的顶层推理强度
    （改变行为、甚至 400）。键仍然删除，但值不搬。
    """
    migrated = _migrate(
        _entry("foreign", provider=provider, settings={"deepseek_reasoning_effort": "high"})
    )
    assert "reasoning_effort" not in migrated
    assert migrated["settings"] == {}


@pytest.mark.parametrize("provider", ["DeepSeek", "deepseek-offical", "DEEPSEEK_OFFICIAL", " deepseek "])
def test_deepseek_provider_aliases_are_moved(provider) -> None:
    migrated = _migrate(
        _entry("ds", provider=provider, settings={"deepseek_reasoning_effort": "max"})
    )
    assert migrated["reasoning_effort"] == "max"


@pytest.mark.parametrize("mode", ["disabled", "DISABLED", "false", "off", "no", "0", False, 0])
def test_thinking_disabled_entries_are_not_moved(mode) -> None:
    """思考已关的条目搬顶层值只会显示一个不生效的推理强度。键照样删除。"""
    migrated = _migrate(
        _entry(
            "off",
            settings={
                "deepseek_thinking_mode": mode,
                "deepseek_reasoning_effort": "high",
            },
        )
    )
    assert "reasoning_effort" not in migrated
    assert migrated["settings"] == {}


@pytest.mark.parametrize("model_type", ["image", "tts", " Image ", "TTS"])
def test_image_and_tts_models_are_not_moved(model_type) -> None:
    migrated = _migrate(
        _entry("media", model_type=model_type, settings={"deepseek_reasoning_effort": "max"})
    )
    assert "reasoning_effort" not in migrated
    assert migrated["settings"] == {}


# ----------------------------------------------------------------------
# 删除：五个 settings 键无条件清除
# ----------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["DeepSeek", "OpenAI", "Anthropic"])
def test_retired_keys_are_always_deleted(provider) -> None:
    migrated = _migrate(
        _entry(
            "a",
            provider=provider,
            settings={
                "temperature": 0.3,
                "top_p": 0.9,
                "deepseek_thinking_mode": "random",
                "deepseek_reasoning_effort": "max",
                "deepseek_random_thinking_probability": 0.5,
                "enabled_params": ["frequency_penalty"],
                "extra_body": {"top_k": 40},
            },
        )
    )
    assert migrated["settings"] == {"temperature": 0.3, "top_p": 0.9}
    for key in _RETIRED_KEYS:
        assert key not in migrated["settings"], key


def test_other_fields_and_sections_are_preserved() -> None:
    old = {
        "version": "0.11.4",
        "bot": {"account": 10001},
        "models": {
            "registry": [
                _entry(
                    "a",
                    settings={"deepseek_thinking_mode": "enabled", "temperature": 0.4},
                    reasoning_effort="high",
                )
            ],
            "assignments": {"primary_chat_model": "a"},
            "custom": {"keep": True},
        },
    }
    new = migrate_v114_to_v115(old)
    assert new["version"] == "0.11.5"
    assert new["bot"] == {"account": 10001}
    assert new["models"]["assignments"] == {"primary_chat_model": "a"}
    assert new["models"]["custom"] == {"keep": True}
    entry = new["models"]["registry"][0]
    assert entry["reasoning_effort"] == "high"
    assert entry["settings"] == {"temperature": 0.4}


def test_migration_is_idempotent() -> None:
    old = {
        "version": "0.11.4",
        "models": {
            "registry": [
                _entry(
                    "a",
                    settings={
                        "deepseek_reasoning_effort": "max",
                        "enabled_params": [],
                        "extra_body": {},
                    }
                )
            ]
        },
    }
    once = migrate_v114_to_v115(old)
    assert once == migrate_v114_to_v115(once)


def test_unrecognised_shapes_and_non_dict_entries_are_kept() -> None:
    assert migrate_v114_to_v115({"version": "0.11.4", "models": "oops"})["models"] == "oops"
    kept = {"registry": "oops", "assignments": {}}
    assert migrate_v114_to_v115({"version": "0.11.4", "models": kept})["models"] == kept
    mixed = {"registry": [{"model_ref": "a"}, "keep-me"]}
    assert (
        migrate_v114_to_v115({"version": "0.11.4", "models": mixed})["models"]["registry"][1]
        == "keep-me"
    )
    # settings 不是 dict：条目原样保留
    entry = {"model_ref": "a", "settings": []}
    assert _migrate(entry)["settings"] == []


def test_missing_models_section_is_fine() -> None:
    assert migrate_v114_to_v115({"version": "0.11.4", "bot": {"account": 1}}) == {
        "version": "0.11.5",
        "bot": {"account": 1},
    }


# ----------------------------------------------------------------------
# Config.load 端到端
# ----------------------------------------------------------------------


def test_load_upgrades_v114_config_and_drops_retired_keys(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OpenAI_URL", raising=False)
    for key, value in _DEEPSEEK_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("neobot_app.config.loader.manager.backup_config", lambda *a, **k: None)
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        'version = "0.11.4"\n'
        "[bot]\naccount = 10001\n\n"
        "[chat]\n\n"
        "[[models.registry]]\n"
        'model_ref = "flash"\n'
        'provider = "DeepSeek"\n'
        'model_name = "deepseek-flash"\n'
        "[models.registry.settings]\n"
        'deepseek_thinking_mode = "enabled"\n'
        'deepseek_reasoning_effort = "xhigh"\n'
        "deepseek_random_thinking_probability = 0.6\n"
        'enabled_params = ["frequency_penalty"]\n'
        "extra_body = { top_k = 40 }\n"
        "temperature = 0.5\n"
        "\n"
        "[models.assignments]\n"
        'primary_chat_model = "flash"\n'
        'agent_model_1 = "flash"\n'
        'agent_model_2 = "flash"\n'
        'agent_model_3 = "flash"\n'
        'vision_model = ""\n'
        'tts_model = ""\n'
        "creator_image_models = []\n",
        encoding="utf-8",
    )

    config = Config.load(cfg_path, BotConfig)

    assert config.version == "0.11.5"
    definition = config.models.by_ref()["flash"]
    # xhigh -> max：旧键删除前必须搬走，否则用户会丢掉推理强度
    assert definition.reasoning_effort == "max"
    assert definition.settings.temperature == 0.5
    for key in _RETIRED_KEYS:
        assert not hasattr(definition.settings, key), key

    raw = cfg_path.read_text(encoding="utf-8")
    assert 'version = "0.11.5"' in raw
    assert 'reasoning_effort = "max"' in raw
    for key in _RETIRED_KEYS:
        assert f"{key} =" not in raw and f"{key}=" not in raw, key

    # 运行时注册链只拿到顶层推理强度
    registered = get_model_registry().get("flash")
    assert registered.settings.reasoning_effort == "max"
    assert not (registered.settings.extra_body or {})
