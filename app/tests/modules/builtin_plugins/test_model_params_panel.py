"""spec(4) Part B：面板侧参数目录（两条渲染路径 + params 折叠）。

覆盖：
- 模型库面板 entry_schema 与本体配置页 read() schema 都过共享后处理器（A17/A18）；
- 面板伪字段 settings.params 在保存时折叠回各可选参数值；
- 已随 Magpie 托管淘汰的字段不再暴露。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from neobot_app.builtin_plugins.dashboard.config_manager import (
    BotConfigManager,
    models_view,
)
from neobot_app.config.schemas.bot import BotConfig
from neobot_chat import get_model_registry

_DEEPSEEK_ENV = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}

_OLD_CONFIG = (
    "[bot]\naccount = 10001\n\n[chat]\n\n"
    "[[models.registry]]\n"
    'model_ref = "ds-a"\n'
    'model_type = "chat"\n'
    'display_name = "测试模型 ds-a"\n'
    'provider = "DeepSeek"\n'
    'model_name = "deepseek-flash"\n'
    "[models.registry.settings]\n"
    "frequency_penalty = 0.0\n"
    "\n[models.assignments]\n"
    'primary_chat_model = "ds-a"\n'
)


@pytest.fixture(autouse=True)
def _clean_registry():
    get_model_registry().clear()
    yield
    get_model_registry().clear()


def _make_manager(tmp_path: Path, monkeypatch) -> tuple[BotConfigManager, Path]:
    for key, value in _DEEPSEEK_ENV.items():
        monkeypatch.setenv(key, value)
    config_path = tmp_path / "bot.toml"
    config_path.write_text(_OLD_CONFIG, encoding="utf-8")
    manager = BotConfigManager(config_path=config_path, backup_dir=tmp_path / "backup")
    return manager, config_path


def _settings_field(fields: list[dict[str, Any]]) -> dict[str, Any]:
    return next(item for item in fields if item["name"] == "settings")


def _pseudo_field(fields: list[dict[str, Any]]) -> dict[str, Any]:
    settings = _settings_field(fields)
    return next(item for item in settings["fields"] if item.get("kind") == "model_params")


def test_entry_schema_and_config_page_schema_both_carry_param_catalog(tmp_path, monkeypatch) -> None:
    """两条渲染路径都出现 hidden 标记与 model_params 伪字段（不新增载荷键）。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)

    # 路径 1：模型库面板 entry_schema
    payload = models_view(manager.instance())
    entry_fields = payload["entry_schema"]
    settings = _settings_field(entry_fields)
    hidden = {item["name"] for item in settings["fields"] if item.get("hidden")}
    assert hidden == {"frequency_penalty", "presence_penalty", "image_api", "image_reference_param"}
    pseudo = _pseudo_field(entry_fields)
    assert pseudo["base_param_names"] == [
        "temperature",
        "max_output_tokens",
        "timeout_seconds",
        "top_p",
    ]
    assert {item["name"] for item in pseudo["catalog"]} == {
        "frequency_penalty",
        "presence_penalty",
        "image_api",
        "image_reference_param",
    }
    # 模型库面板不新增顶层载荷键（目录内嵌在伪字段里）
    assert "param_catalog" not in payload

    # 路径 2：本体配置页 read() 的 schema（models.registry 是 model_list）
    document = manager.read()
    schema = document["schema"]
    models_group = next(item for item in schema if item["name"] == "models")
    registry_group = next(
        item for item in models_group["fields"] if item["name"] == "registry"
    )
    assert registry_group["kind"] == "model_list"
    entry_fields_page = registry_group["items"][0]["fields"]
    pseudo_page = _pseudo_field(entry_fields_page)
    assert pseudo_page["kind"] == "model_params"
    assert pseudo_page["path"][-1] == "params"
    hidden_page = {
        item["name"] for item in _settings_field(entry_fields_page)["fields"] if item.get("hidden")
    }
    assert "image_api" in hidden_page

    # 伪字段自带当前值（面板据此渲染已添加参数）
    assert "values" in pseudo_page["value"]


def test_retired_fields_are_not_exposed_on_either_path(tmp_path, monkeypatch) -> None:
    """已随 Magpie 托管删除的 5 个 settings 字段与旧提示位都不再暴露给面板。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)
    payload = models_view(manager.instance())

    settings = {
        item["name"]: item
        for item in _settings_field(payload["entry_schema"])["fields"]
    }
    for removed in (
        "deepseek_thinking_mode",
        "deepseek_reasoning_effort",
        "deepseek_random_thinking_probability",
        "enabled_params",
        "extra_body",
    ):
        assert removed not in settings, removed

    pseudo = _pseudo_field(payload["entry_schema"])
    assert "enabled_params" not in pseudo
    assert "extra_body" not in pseudo
    assert "unknown_params" not in pseudo
    assert "inapplicable_params" not in pseudo

    entry = next(item for item in payload["library"] if item["model_ref"] == "ds-a")
    assert "params_inferred" not in entry
    for removed in (
        "deepseek_thinking_mode",
        "deepseek_reasoning_effort",
        "deepseek_random_thinking_probability",
        "enabled_params",
        "extra_body",
    ):
        assert removed not in entry["entry"]["settings"], removed


def test_config_page_save_folds_params_pseudo_field(tmp_path, monkeypatch) -> None:
    """本体配置页保存：settings.params 折叠回真实字段，不产生未知配置项。"""
    manager, config_path = _make_manager(tmp_path, monkeypatch)

    draft = {
        "models": {
            "registry": [
                {
                    "model_ref": "ds-a",
                    "model_type": "chat",
                    "display_name": "测试模型 ds-a",
                    "provider": "DeepSeek",
                    "model_name": "deepseek-flash",
                    "settings": {
                        "temperature": 0.8,
                        "frequency_penalty": 0.0,
                        "params": {
                            "values": {
                                "frequency_penalty": 0.25,
                                "no_such_param": 1,
                            },
                        },
                    },
                }
            ]
        }
    }
    # 折叠后不应有未知配置项错误
    errors = manager.validate(config=draft)
    assert errors == [], errors

    manager.save(config=draft, expected_revision=manager.revision())

    raw = config_path.read_text(encoding="utf-8")
    assert "[models.registry.settings.params]" not in raw
    assert not any(line.strip().startswith("params") for line in raw.splitlines())
    saved = manager.instance().models.by_ref()["ds-a"].settings
    assert saved.frequency_penalty == 0.25
    assert saved.temperature == 0.8


def test_model_library_upsert_folds_params_pseudo_field(tmp_path, monkeypatch) -> None:
    """模型库保存：即使前端漏了同步，后端也会折叠 settings.params。"""
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    resolved: dict[str, Any] = {}
    manager.update_models(
        upsert={
            "model_ref": "ds-a",
            "model_type": "chat",
            "provider": "DeepSeek",
            "model_name": "deepseek-flash",
            "settings": {
                "frequency_penalty": 0.0,
                "params": {"values": {"frequency_penalty": 0.25}},
            },
        },
        resolved=resolved,
        expected_revision=manager.revision(),
    )
    saved = manager.instance().models.by_ref()["ds-a"].settings
    assert saved.frequency_penalty == 0.25
    raw = config_path.read_text(encoding="utf-8")
    assert "[models.registry.settings.params]" not in raw
    assert not any(line.strip().startswith("params") for line in raw.splitlines())


def test_reasoning_effort_top_level_field_visible_on_both_panel_paths(tmp_path, monkeypatch) -> None:
    """顶层推理强度字段：模型库弹窗与本体配置页两条渲染路径都带分组下拉元数据。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)

    payload = models_view(manager.instance())
    entry_field = next(item for item in payload["entry_schema"] if item["name"] == "reasoning_effort")
    assert entry_field["default"] == ""
    assert entry_field["options"][0] == ""
    assert entry_field["options_strict"] is True
    assert entry_field["option_labels"]["claude:max"] == "Claude 系 · max（最高）"
    assert [group["label"] for group in entry_field["option_groups"]] == [
        "OpenAI 系（reasoning_effort）",
        "Claude 系（output_config.effort）",
    ]

    document = manager.read()
    models_group = next(item for item in document["schema"] if item["name"] == "models")
    registry_group = next(item for item in models_group["fields"] if item["name"] == "registry")
    page_field = next(
        item for item in registry_group["items"][0]["fields"] if item["name"] == "reasoning_effort"
    )
    assert page_field["options"] == entry_field["options"]
    assert page_field["option_labels"] == entry_field["option_labels"]
    assert page_field["option_groups"] == entry_field["option_groups"]


def test_config_page_save_persists_top_level_reasoning_effort(tmp_path, monkeypatch) -> None:
    """本体配置页保存：顶层 reasoning_effort 原样落盘（与模型库弹窗同一条配置路径）。"""
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    draft = {
        "models": {
            "registry": [
                {
                    "model_ref": "ds-a",
                    "model_type": "chat",
                    "display_name": "测试模型 ds-a",
                    "provider": "DeepSeek",
                    "model_name": "deepseek-flash",
                    "reasoning_effort": "max",
                    "settings": {"temperature": 0.8},
                }
            ]
        }
    }
    errors = manager.validate(config=draft)
    assert errors == [], errors

    manager.save(config=draft, expected_revision=manager.revision())

    assert manager.instance().models.by_ref()["ds-a"].reasoning_effort == "max"
    raw = config_path.read_text(encoding="utf-8")
    assert 'reasoning_effort = "max"' in raw


def test_models_view_labels_reasoning_effort_effectiveness() -> None:
    """面板行必须标出「实际下发 / 不生效」，而不是显示一个根本没发出去的档位。"""
    from types import SimpleNamespace

    from neobot_app.config.schemas.bot import ModelDefinition, Models

    models = Models(
        registry=[
            ModelDefinition(
                model_ref="ds-low",
                provider="DeepSeek",
                model_name="deepseek-flash",
                reasoning_effort="low",
            ),
            ModelDefinition(
                model_ref="ds-claude",
                provider="DeepSeek",
                model_name="deepseek-flash",
                reasoning_effort="claude:max",
            ),
            ModelDefinition(
                model_ref="anth",
                provider="Anthropic",
                model_name="claude-sonnet-4",
                reasoning_effort="high",
            ),
            ModelDefinition(
                model_ref="img",
                provider="OpenAI",
                model_name="gpt-image-1",
                model_type="image",
                reasoning_effort="max",
            ),
            ModelDefinition(
                model_ref="plain",
                provider="OpenAI",
                model_name="gpt-5",
                reasoning_effort="",
            ),
        ]
    )
    payload = models_view(SimpleNamespace(models=models))
    labels = {row["model_ref"]: row["reasoning_effort_label"] for row in payload["library"]}

    assert labels["ds-low"] == "low"
    assert labels["ds-claude"] == "Claude 系 · max（DeepSeek 不支持 Claude 系）"
    assert labels["anth"] == "Claude 系 · high"
    assert labels["img"] == "max（该模型类型不生效）"
    assert labels["plain"] == ""
