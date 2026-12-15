"""面板侧「对 Magpie 无意义字段」的收敛：隐藏、保存清理、旧键不阻断保存。

三条路径都要照顾到：
- 模型库面板的 ``entry_schema``（没有实例值 → 只带 ``magpie_hidden`` 标记，前端按草稿 provider 过滤）；
- 本体配置页 ``read()`` 的 schema（有实例值 → 服务端逐条目隐藏）；
- 两条保存路径（``update_models`` / ``save``）都不把被裁字段写进 config.toml，
  且文件里残留的旧键不会把保存拦成「未知配置项」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from neobot_app.builtin_plugins.dashboard.config_manager import (
    BotConfigManager,
    models_view,
)
from neobot_chat import get_model_registry

_DEEPSEEK_ENV = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}

_CONFIG = (
    "[bot]\naccount = 10001\n\n[chat]\n\n"
    "[[models.registry]]\n"
    'model_ref = "ds-a"\n'
    'model_type = "chat"\n'
    'display_name = "测试模型 ds-a"\n'
    'provider = "DeepSeek"\n'
    'model_name = "deepseek-flash"\n'
    "use_system_proxy = true\n"
    'balance_query_hint = "GET https://api.deepseek.com/user/balance"\n'
    "\n"
    "[[models.registry]]\n"
    'model_ref = "gw-a"\n'
    'model_type = "chat"\n'
    'display_name = "网关模型"\n'
    'provider = "magpie"\n'
    'model_name = "deepseek/deepseek-flash"\n'
    "\n[models.assignments]\n"
    'primary_chat_model = "ds-a"\n'
)

_HIDDEN_ON_MAGPIE = ("use_system_proxy", "balance_query_hint", "billing_script", "billing_config")


@pytest.fixture(autouse=True)
def _clean_registry():
    get_model_registry().clear()
    yield
    get_model_registry().clear()


def _make_manager(tmp_path: Path, monkeypatch, source: str = _CONFIG) -> tuple[BotConfigManager, Path]:
    for key, value in _DEEPSEEK_ENV.items():
        monkeypatch.setenv(key, value)
    config_path = tmp_path / "bot.toml"
    config_path.write_text(source, encoding="utf-8")
    manager = BotConfigManager(config_path=config_path, backup_dir=tmp_path / "backup")
    return manager, config_path


def _fields_by_name(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in fields}


# ----------------------------------------------------------------------
# P0：隐藏
# ----------------------------------------------------------------------


def test_entry_schema_marks_magpie_hidden_fields(tmp_path, monkeypatch) -> None:
    """模型库面板没有实例值：字段描述带 magpie_hidden 标记，前端按草稿 provider 过滤。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)
    fields = _fields_by_name(models_view(manager.instance())["entry_schema"])

    for name in _HIDDEN_ON_MAGPIE:
        assert fields[name].get("magpie_hidden") is True, name
        # 标记不等于隐藏：原生供应商条目仍然要展示这些字段
        assert fields[name]["hidden"] is False
    for name in ("native_vision", "provider", "model_name", "reasoning_effort", "settings"):
        assert not fields[name].get("magpie_hidden"), name

    # 价格不是隐藏而是标注：本地只做估算
    assert fields["pricing"]["magpie_note"] == "仅本地估算，网关另有账"
    assert fields["pricing"]["hidden"] is False

    # billing_metric 已从 schema 删除（全仓无读者）
    pricing_children = _fields_by_name(fields["pricing"]["fields"])
    assert "billing_metric" not in pricing_children
    assert set(pricing_children) == {
        "input_price_per_mtokens",
        "output_price_per_mtokens",
        "cache_hit_price_per_mtokens",
    }


def test_config_page_hides_fields_per_entry_provider(tmp_path, monkeypatch) -> None:
    """本体配置页有实例值：服务端按条目自己的 provider 隐藏（Magpie 隐藏、原生照常）。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)
    schema = manager.read()["schema"]
    models_group = next(item for item in schema if item["name"] == "models")
    registry = next(item for item in models_group["fields"] if item["name"] == "registry")
    provider_of = {
        next(field["value"] for field in item["fields"] if field["name"] == "provider"): {
            field["name"]: field for field in item["fields"]
        }
        for item in registry["items"]
    }

    magpie_entry = provider_of["magpie"]
    native_entry = provider_of["DeepSeek"]
    for name in _HIDDEN_ON_MAGPIE:
        assert magpie_entry[name]["hidden"] is True, name
        assert native_entry[name]["hidden"] is False, name
    # pricing 对 Magpie 条目带「仅本地估算」说明
    assert "仅本地估算，网关另有账" in magpie_entry["pricing"]["description"]
    assert "仅本地估算" not in native_entry["pricing"]["description"]
    # 空白模板不做判定
    template = _fields_by_name(registry["item_fields"])
    assert template["use_system_proxy"]["hidden"] is False


def test_views_report_proxy_and_balance_flags_as_false_for_magpie(tmp_path, monkeypatch) -> None:
    """列表行不再把空转开关当成有效能力（use_system_proxy / has_balance_hint）。"""
    manager, _ = _make_manager(tmp_path, monkeypatch)
    library = {
        item["model_ref"]: item for item in models_view(manager.instance())["library"]
    }
    assert library["ds-a"]["use_system_proxy"] is True
    assert library["ds-a"]["has_balance_hint"] is True
    assert library["gw-a"]["is_magpie"] is True
    assert library["gw-a"]["use_system_proxy"] is False
    assert library["gw-a"]["has_balance_hint"] is False


# ----------------------------------------------------------------------
# P1：保存时清理
# ----------------------------------------------------------------------


def test_upsert_magpie_entry_does_not_write_pruned_fields(tmp_path, monkeypatch) -> None:
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    resolved: dict[str, Any] = {}
    manager.update_models(
        upsert={
            "model_ref": "gw-b",
            "model_type": "chat",
            "provider": "magpie",
            "model_name": "deepseek/deepseek-chat",
            "use_system_proxy": True,
            "balance_query_hint": "GET https://api.deepseek.com/user/balance",
            "billing_script": "",
            "billing_config": {"price_per_call": 0.01},
        },
        resolved=resolved,
        expected_revision=manager.revision(),
    )
    raw = config_path.read_text(encoding="utf-8")
    gw_section = raw.split('model_ref = "gw-b"')[1].split("[[models.registry]]")[0]
    for name in ("use_system_proxy", "balance_query_hint", "billing_config"):
        assert name not in gw_section, name
    # 被删的字段名回传给面板（API 响应里的 pruned_fields）
    assert resolved["pruned"] == ["balance_query_hint", "billing_config", "use_system_proxy"]


def test_upsert_native_entry_keeps_its_fields(tmp_path, monkeypatch) -> None:
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    resolved: dict[str, Any] = {}
    manager.update_models(
        upsert={
            "model_ref": "native-b",
            "model_type": "chat",
            "provider": "DeepSeek",
            "model_name": "deepseek-chat",
            "use_system_proxy": True,
            "balance_query_hint": "GET https://api.deepseek.com/user/balance",
            "billing_script": "",
            "billing_config": {"price_per_call": 0.01},
        },
        resolved=resolved,
        expected_revision=manager.revision(),
    )
    raw = config_path.read_text(encoding="utf-8")
    native_section = raw.split('model_ref = "native-b"')[1].split("[[models.registry]]")[0]
    assert "use_system_proxy = true" in native_section
    assert "balance_query_hint" in native_section
    assert "billing_config" in raw
    assert "pruned" not in resolved


def test_upsert_keeps_billing_script_of_magpie_entry(tmp_path, monkeypatch) -> None:
    """用户手写的计价脚本不自动删（可能是自建脚本），只是面板不再展示。"""
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    manager.update_models(
        upsert={
            "model_ref": "gw-b",
            "model_type": "chat",
            "provider": "magpie",
            "model_name": "deepseek/deepseek-chat",
            "billing_script": "my_custom_script",
            "billing_config": {"price_per_call": 0.01},
        },
        expected_revision=manager.revision(),
    )
    raw = config_path.read_text(encoding="utf-8")
    gw_section = raw.split('model_ref = "gw-b"')[1].split("[[models.registry]]")[0]
    assert 'billing_script = "my_custom_script"' in gw_section
    assert "billing_config" in raw


def test_config_page_save_prunes_magpie_entries(tmp_path, monkeypatch) -> None:
    manager, config_path = _make_manager(tmp_path, monkeypatch)
    draft = {
        "models": {
            "registry": [
                {
                    "model_ref": "gw-b",
                    "model_type": "chat",
                    "display_name": "网关模型",
                    "provider": "magpie",
                    "model_name": "deepseek/deepseek-chat",
                    "use_system_proxy": True,
                    "balance_query_hint": "hint",
                    "billing_config": {"price_per_call": 0.01},
                    "settings": {"temperature": 0.8},
                },
                {
                    "model_ref": "ds-a",
                    "model_type": "chat",
                    "display_name": "测试模型 ds-a",
                    "provider": "DeepSeek",
                    "model_name": "deepseek-flash",
                    "use_system_proxy": True,
                    "balance_query_hint": "hint",
                    "settings": {"temperature": 0.8},
                },
            ]
        }
    }
    errors = manager.validate(config=draft)
    assert errors == [], errors

    manager.save(config=draft, expected_revision=manager.revision())

    gw_section = config_path.read_text(encoding="utf-8").split('model_ref = "gw-b"')[1]
    gw_section = gw_section.split('model_ref = "ds-a"')[0]
    assert "use_system_proxy" not in gw_section
    assert "balance_query_hint" not in gw_section
    assert "billing_config" not in gw_section
    saved_native = manager.instance().models.by_ref()["ds-a"]
    assert saved_native.use_system_proxy is True
    assert saved_native.balance_query_hint == "hint"


# ----------------------------------------------------------------------
# R5：已删字段的旧键不能阻断保存
# ----------------------------------------------------------------------


def test_stale_billing_metric_does_not_block_model_save(tmp_path, monkeypatch) -> None:
    """旧配置里的 pricing.billing_metric 由保存路径先清掉，不报「未知配置项」。"""
    stale = (
        "[bot]\naccount = 10001\n\n[chat]\n\n"
        "[[models.registry]]\n"
        'model_ref = "ds-a"\n'
        'model_type = "chat"\n'
        'provider = "DeepSeek"\n'
        'model_name = "deepseek-flash"\n'
        "\n[models.registry.pricing]\n"
        'billing_metric = "tokens"\n'
        "input_price_per_mtokens = 2.0\n"
        "\n[models.assignments]\n"
        'primary_chat_model = "ds-a"\n'
    )
    manager, config_path = _make_manager(tmp_path, monkeypatch, source=stale)
    assert "billing_metric" in config_path.read_text(encoding="utf-8")

    resolved: dict[str, Any] = {}
    manager.update_models(
        upsert={
            "model_ref": "gw-b",
            "model_type": "chat",
            "provider": "magpie",
            "model_name": "deepseek/deepseek-chat",
        },
        resolved=resolved,
        expected_revision=manager.revision(),
    )
    raw = config_path.read_text(encoding="utf-8")
    assert "billing_metric" not in raw
    assert 'model_ref = "gw-b"' in raw


def test_stale_billing_metric_does_not_block_config_page_save(tmp_path, monkeypatch) -> None:
    manager, _ = _make_manager(tmp_path, monkeypatch)
    draft = {
        "models": {
            "registry": [
                {
                    "model_ref": "ds-a",
                    "model_type": "chat",
                    "display_name": "测试模型 ds-a",
                    "provider": "DeepSeek",
                    "model_name": "deepseek-flash",
                    "pricing": {
                        "input_price_per_mtokens": 2.0,
                        "billing_metric": "tokens",
                    },
                }
            ]
        }
    }
    assert manager.validate(config=draft) == []
    # 原文模式的校验同样不该因为已删字段报错
    source = (
        'version = "0.11.6"\n\n'
        "[[models.registry]]\n"
        'model_ref = "ds-a"\n'
        'provider = "DeepSeek"\n'
        'model_name = "deepseek-flash"\n'
        "[models.registry.pricing]\n"
        'billing_metric = "tokens"\n'
    )
    assert manager.validate(source=source) == []
