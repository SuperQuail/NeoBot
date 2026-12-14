"""模型字段收敛规则（config/model_prune.py）的单元测试。

覆盖 P0（面板按 provider 隐藏）/ P1（保存前清理）/ P2（迁移删除）共用的那一份判据：
「什么算 Magpie 条目」「哪些字段对 Magpie 无意义」「哪些原生供应商的值绝不能被删」。
"""

from __future__ import annotations

from typing import Any

import pytest
import tomlkit

from neobot_app.config.model_prune import (
    MAGPIE_HIDDEN_META,
    MAGPIE_NOTE_META,
    MAGPIE_PRICING_NOTE,
    MAGPIE_RETIRED_FIELDS,
    RETIRED_PRICING_FIELDS,
    apply_config_schema_visibility,
    apply_entry_visibility,
    prune_config,
    prune_config_document,
    prune_entry,
    prune_registry,
)
from neobot_app.config.schemas.bot import ModelDefinition, ModelPricing

#: 面板必须按 provider 隐藏的模型条目字段（模型库面板 + 本体配置页）
_HIDDEN_BY_MAGPIE = ("use_system_proxy", "balance_query_hint", "billing_script", "billing_config")


def _field(model_cls: type, name: str) -> Any:
    from dataclasses import fields

    return next(item for item in fields(model_cls) if item.name == name)


# ----------------------------------------------------------------------
# schema metadata：哪些字段被标成「Magpie 无意义」
# ----------------------------------------------------------------------


@pytest.mark.parametrize("name", _HIDDEN_BY_MAGPIE)
def test_hidden_fields_carry_the_magpie_marker(name) -> None:
    assert _field(ModelDefinition, name).metadata.get(MAGPIE_HIDDEN_META) is True


@pytest.mark.parametrize("name", ("model_name", "provider", "native_vision", "reasoning_effort"))
def test_fields_still_needed_by_magpie_are_not_hidden(name) -> None:
    assert not _field(ModelDefinition, name).metadata.get(MAGPIE_HIDDEN_META)


def test_pricing_is_annotated_not_hidden() -> None:
    """价格只能标注成「本地估算」，不能隐藏：非 Agent 路径仍用它估算金额。"""
    metadata = _field(ModelDefinition, "pricing").metadata
    assert metadata.get(MAGPIE_NOTE_META) == MAGPIE_PRICING_NOTE
    assert not metadata.get(MAGPIE_HIDDEN_META)


def test_billing_metric_is_gone_from_the_schema() -> None:
    """billing_metric 全仓无读者：schema 里也删掉，旧键由 0.11.6 迁移清理。"""
    assert "billing_metric" not in {f.name for f in ModelPricing.__dataclass_fields__.values()}
    assert RETIRED_PRICING_FIELDS == ("billing_metric",)
    assert set(MAGPIE_RETIRED_FIELDS) == {"use_system_proxy", "balance_query_hint"}


# ----------------------------------------------------------------------
# prune_entry
# ----------------------------------------------------------------------


def test_prune_entry_cleans_magpie_entry() -> None:
    entry = {
        "model_ref": "gw",
        "provider": "magpie",
        "model_name": "deepseek/deepseek-flash",
        "use_system_proxy": True,
        "balance_query_hint": "GET https://example.test/balance",
        "pricing": {"input_price_per_mtokens": 1.0, "billing_metric": "tokens"},
        "native_vision": True,
    }
    pruned, removed = prune_entry(entry)
    assert set(removed) == {"use_system_proxy", "balance_query_hint", "pricing.billing_metric"}
    assert pruned == {
        "model_ref": "gw",
        "provider": "magpie",
        "model_name": "deepseek/deepseek-flash",
        "pricing": {"input_price_per_mtokens": 1.0},
        "native_vision": True,
    }
    # 不改传入的 dict（调用方可能还要用它算 diff）
    assert "use_system_proxy" in entry


def test_prune_entry_leaves_native_entry_alone() -> None:
    entry = {
        "model_ref": "native",
        "provider": "DeepSeek",
        "use_system_proxy": True,
        "balance_query_hint": "hint",
        "billing_config": {"price_per_call": 0.01},
    }
    pruned, removed = prune_entry(entry)
    assert removed == {}
    assert pruned is entry


def test_prune_entry_drops_billing_config_only_without_script() -> None:
    with_config = {
        "model_ref": "gw",
        "provider": "magpie",
        "billing_script": "",
        "billing_config": {"price_per_call": 0.01},
    }
    pruned, removed = prune_entry(with_config)
    assert removed == {"billing_config": {"price_per_call": 0.01}}
    assert "billing_config" not in pruned

    with_script = {**with_config, "billing_script": "my_script"}
    pruned, removed = prune_entry(with_script)
    assert removed == {}
    assert pruned["billing_config"] == {"price_per_call": 0.01}


def test_prune_entry_is_idempotent() -> None:
    entry = {"model_ref": "gw", "provider": "magpie", "use_system_proxy": True}
    once, _ = prune_entry(entry)
    twice, removed = prune_entry(once)
    assert removed == {}
    assert twice == once


def test_prune_entry_tolerates_odd_shapes() -> None:
    assert prune_entry("oops") == ("oops", {})
    pruned, removed = prune_entry({"provider": "magpie", "pricing": "oops", "use_system_proxy": 1})
    assert pruned["pricing"] == "oops"
    assert removed == {"use_system_proxy": 1}


def test_prune_registry_reports_every_entry() -> None:
    entries = [
        {"model_ref": "gw", "provider": "magpie", "use_system_proxy": True},
        {"model_ref": "native", "provider": "DeepSeek", "use_system_proxy": True},
        "keep-me",
    ]
    pruned, report = prune_registry(entries)
    assert pruned[1] == entries[1]
    assert pruned[2] == "keep-me"
    assert report == [{"model_ref": "gw", "removed": {"use_system_proxy": True}}]


def test_prune_registry_without_entries_is_a_noop() -> None:
    entries: list[Any] = [{"model_ref": "native", "provider": "DeepSeek"}]
    pruned, report = prune_registry(entries)
    assert report == []
    assert pruned == entries


def test_prune_config_keeps_other_sections() -> None:
    config = {
        "version": "0.11.5",
        "bot": {"account": 1},
        "models": {
            "registry": [{"model_ref": "gw", "provider": "magpie", "use_system_proxy": True}],
            "assignments": {"primary_chat_model": "gw"},
        },
    }
    pruned, report = prune_config(config)
    assert report and report[0]["model_ref"] == "gw"
    assert pruned["bot"] == {"account": 1}
    assert pruned["models"]["assignments"] == {"primary_chat_model": "gw"}
    assert "use_system_proxy" not in pruned["models"]["registry"][0]
    # 原配置不被就地修改
    assert config["models"]["registry"][0]["use_system_proxy"] is True


@pytest.mark.parametrize(
    "config",
    ["oops", {"models": "oops"}, {"models": {"registry": "oops"}}, {"bot": {}}],
)
def test_prune_config_ignores_unrecognised_shapes(config) -> None:
    pruned, report = prune_config(config)
    assert report == []
    assert pruned == config


# ----------------------------------------------------------------------
# 展示层可见性
# ----------------------------------------------------------------------


def _descriptor(name: str, **extra: Any) -> dict[str, Any]:
    base = {"name": name, "kind": "scalar", "hidden": False, "description": f"{name} 说明"}
    base.update(extra)
    return base


def test_visibility_hides_magpie_fields_only_for_magpie_entries() -> None:
    fields = [
        _descriptor("provider"),
        _descriptor("use_system_proxy", magpie_hidden=True),
        _descriptor("native_vision"),
        _descriptor("pricing", kind="group", fields=[_descriptor("input_price_per_mtokens")]),
    ]
    magpie_fields = apply_entry_visibility([dict(item) for item in fields], is_magpie=True)
    by_name = {item["name"]: item for item in magpie_fields}
    assert by_name["use_system_proxy"]["hidden"] is True
    assert by_name["native_vision"]["hidden"] is False

    native_fields = apply_entry_visibility([dict(item) for item in fields], is_magpie=False)
    assert {item["name"]: item for item in native_fields}["use_system_proxy"]["hidden"] is False


def test_visibility_appends_the_pricing_note_only_for_magpie_entries() -> None:
    def pricing_field() -> dict[str, Any]:
        return _descriptor("pricing", kind="group", magpie_note=MAGPIE_PRICING_NOTE)

    flagged = apply_entry_visibility([pricing_field()], is_magpie=True)[0]
    assert flagged["description"] == f"pricing 说明（{MAGPIE_PRICING_NOTE}）"
    untouched = apply_entry_visibility([pricing_field()], is_magpie=False)[0]
    assert untouched["description"] == "pricing 说明"


def test_config_schema_visibility_walks_model_list_items() -> None:
    """本体配置页的 schema：按每个条目自己的 provider 值决定隐藏（条目有实例值）。"""
    schema = [
        {
            "name": "models",
            "kind": "group",
            "fields": [
                {
                    "name": "registry",
                    "kind": "model_list",
                    "item_fields": [_descriptor("use_system_proxy", magpie_hidden=True)],
                    "items": [
                        {
                            "index": 0,
                            "fields": [
                                _descriptor("provider", value="magpie"),
                                _descriptor("use_system_proxy", magpie_hidden=True, value=False),
                            ],
                        },
                        {
                            "index": 1,
                            "fields": [
                                _descriptor("provider", value="DeepSeek"),
                                _descriptor("use_system_proxy", magpie_hidden=True, value=True),
                            ],
                        },
                    ],
                }
            ],
        }
    ]
    apply_config_schema_visibility(schema)
    registry = schema[0]["fields"][0]
    magpie_entry = {item["name"]: item for item in registry["items"][0]["fields"]}
    native_entry = {item["name"]: item for item in registry["items"][1]["fields"]}
    assert magpie_entry["use_system_proxy"]["hidden"] is True
    assert native_entry["use_system_proxy"]["hidden"] is False
    # 空白模板（item_fields）不做判定
    assert registry["item_fields"][0]["hidden"] is False


# ----------------------------------------------------------------------
# 写盘前的文档清理（补全会把默认值写回来，必须再删一次）
# ----------------------------------------------------------------------


def test_prune_config_document_deletes_keys_from_toml_document() -> None:
    document = tomlkit.parse(
        'version = "0.11.6"\n'
        "[[models.registry]]\n"
        'model_ref = "gw"\n'
        'provider = "magpie"\n'
        'model_name = "deepseek/deepseek-flash"\n'
        "use_system_proxy = true\n"
        'balance_query_hint = "hint"\n'
        "[models.registry.pricing]\n"
        "input_price_per_mtokens = 1.0\n"
        'billing_metric = "tokens"\n'
        "\n"
        "[[models.registry]]\n"
        'model_ref = "native"\n'
        'provider = "DeepSeek"\n'
        'model_name = "deepseek-flash"\n'
        "use_system_proxy = true\n"
    )
    report = prune_config_document(document)
    assert [item["model_ref"] for item in report] == ["gw"]
    rendered = tomlkit.dumps(document)
    gw_section, native_section = rendered.split('model_ref = "native"')
    assert "use_system_proxy" not in gw_section
    assert "balance_query_hint" not in gw_section
    assert "billing_metric" not in gw_section
    # 原生条目一个键都不动
    assert "use_system_proxy = true" in native_section


def test_prune_config_document_ignores_unrecognised_shapes() -> None:
    assert prune_config_document({"models": "oops"}) == []
    assert prune_config_document({"models": {"registry": "oops"}}) == []
    assert prune_config_document("oops") == []
