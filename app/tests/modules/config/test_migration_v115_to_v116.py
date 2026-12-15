"""0.11.5 -> 0.11.6：清理对 Magpie 托管条目无意义的模型字段。

三件事：
1. Magpie 条目（provider / ``@magpie`` 标记 / 回环网关地址）删 ``use_system_proxy``
   与 ``balance_query_hint``，``billing_script`` 留空时连 ``billing_config`` 一起删；
2. 所有条目删 ``pricing.billing_metric``（schema 已无该字段，全仓也无读者）；
3. 被删值写进 ``config_backup/model_prune_0.11.6.json``。

原生供应商条目的值一律保留 —— 那里的两个开关是真生效的。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from neobot_app.config.loader.manager import Config
from neobot_app.config.migrations import migrate_v115_to_v116
from neobot_app.config.schemas.bot import BotConfig
from neobot_chat import get_model_registry

_DEEPSEEK_KEYS = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    get_model_registry().clear()
    backup_dir = tmp_path / "config_backup"
    # 快照落盘目录指到临时目录，别污染真实数据目录
    monkeypatch.setattr(
        "neobot_app.config.model_prune.prune_backup_dir", lambda: backup_dir
    )
    yield backup_dir
    get_model_registry().clear()


def _entry(model_ref: str, *, provider: str = "magpie", **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "model_ref": model_ref,
        "provider": provider,
        "model_name": "deepseek/deepseek-flash",
    }
    entry.update(extra)
    return entry


def _migrate(entry: Any, *, version: str = "0.11.5") -> dict[str, Any]:
    new = migrate_v115_to_v116({"version": version, "models": {"registry": [entry]}})
    return new["models"]["registry"][0]


# ----------------------------------------------------------------------
# Magpie 条目：删 use_system_proxy / balance_query_hint
# ----------------------------------------------------------------------


def test_magpie_entry_drops_proxy_and_balance_hint() -> None:
    migrated = _migrate(
        _entry(
            "gw",
            use_system_proxy=True,
            balance_query_hint="GET https://api.deepseek.com/user/balance",
            native_vision=True,
        )
    )
    assert "use_system_proxy" not in migrated
    assert "balance_query_hint" not in migrated
    # 其它字段（含真正生效的 native_vision）原样保留
    assert migrated["native_vision"] is True
    assert migrated["model_name"] == "deepseek/deepseek-flash"


@pytest.mark.parametrize("provider", ["magpie", "Magpie", " MAGPIE "])
def test_magpie_provider_name_is_case_insensitive(provider) -> None:
    migrated = _migrate(_entry("gw", provider=provider, use_system_proxy=True))
    assert "use_system_proxy" not in migrated


@pytest.mark.parametrize("mark", ["@magpie", "@magpie:creator", " @MAGPIE "])
def test_magpie_api_key_marker_is_recognised(mark) -> None:
    migrated = _migrate(
        _entry("gw", provider="OpenAI-Compatible", api_key=mark, use_system_proxy=True)
    )
    assert "use_system_proxy" not in migrated


def test_loopback_gateway_base_url_is_recognised() -> None:
    migrated = _migrate(
        _entry(
            "gw",
            provider="custom",
            base_url="http://127.0.0.1:9983/v1",
            balance_query_hint="hint",
        )
    )
    assert "balance_query_hint" not in migrated


# ----------------------------------------------------------------------
# 原生条目：一个键都不能动
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider", ["DeepSeek", "OpenAI", "Anthropic", "硅基流动", "SiliconFlow", ""]
)
def test_native_entries_are_untouched(provider) -> None:
    entry = _entry(
        "native",
        provider=provider,
        use_system_proxy=True,
        balance_query_hint="GET https://api.deepseek.com/user/balance",
        billing_config={"price_per_call": 0.01},
    )
    migrated = _migrate(entry)
    assert migrated == entry


def test_native_proxy_flag_survives_alongside_magpie_entry() -> None:
    """混合场景：迁移只动 Magpie 那几条，原生条目的代理开关保留。"""
    old = {
        "version": "0.11.5",
        "models": {
            "registry": [
                _entry("gw", use_system_proxy=True, balance_query_hint="hint"),
                _entry("native", provider="DeepSeek", use_system_proxy=True),
            ]
        },
    }
    new = migrate_v115_to_v116(old)
    registry = {item["model_ref"]: item for item in new["models"]["registry"]}
    assert "use_system_proxy" not in registry["gw"]
    assert registry["native"]["use_system_proxy"] is True


# ----------------------------------------------------------------------
# billing_script / billing_config
# ----------------------------------------------------------------------


def test_billing_config_dropped_when_script_empty() -> None:
    migrated = _migrate(
        _entry("gw", billing_script="", billing_config={"price_per_call": 0.01})
    )
    assert "billing_config" not in migrated
    assert not migrated.get("billing_script")


def test_billing_script_and_config_survive_when_script_is_set() -> None:
    """用户自建/手写的计价脚本不能被悄悄删掉。"""
    migrated = _migrate(
        _entry(
            "gw",
            billing_script="my_custom_script",
            billing_config={"price_per_call": 0.01},
        )
    )
    assert migrated["billing_script"] == "my_custom_script"
    assert migrated["billing_config"] == {"price_per_call": 0.01}


def test_native_entry_keeps_billing_config_without_script() -> None:
    entry = _entry("native", provider="DeepSeek", billing_config={"price_per_call": 1})
    assert _migrate(entry) == entry


# ----------------------------------------------------------------------
# pricing.billing_metric：与 provider 无关，所有条目都删
# ----------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["magpie", "DeepSeek", "OpenAI"])
def test_billing_metric_is_dropped_for_every_provider(provider) -> None:
    migrated = _migrate(
        _entry(
            "any",
            provider=provider,
            pricing={
                "input_price_per_mtokens": 2.0,
                "output_price_per_mtokens": 8.0,
                "cache_hit_price_per_mtokens": 0.04,
                "billing_metric": "funaudiollm/cosyvoice2-0.5b.utf8-bytes",
            },
        )
    )
    assert migrated["pricing"] == {
        "input_price_per_mtokens": 2.0,
        "output_price_per_mtokens": 8.0,
        "cache_hit_price_per_mtokens": 0.04,
    }


def test_pricing_table_is_removed_when_only_billing_metric_was_set() -> None:
    migrated = _migrate(
        _entry("any", provider="DeepSeek", pricing={"billing_metric": "tokens"})
    )
    assert "pricing" not in migrated


def test_pricing_without_billing_metric_is_untouched() -> None:
    pricing = {"input_price_per_mtokens": 2.0}
    entry = _entry("any", provider="DeepSeek", pricing=dict(pricing))
    assert _migrate(entry) == entry


# ----------------------------------------------------------------------
# 幂等 / 快照 / 形态不可识别
# ----------------------------------------------------------------------


def test_migration_is_idempotent() -> None:
    old = {
        "version": "0.11.5",
        "models": {
            "registry": [
                _entry(
                    "gw",
                    use_system_proxy=True,
                    balance_query_hint="hint",
                    pricing={"billing_metric": "tokens", "input_price_per_mtokens": 1.0},
                )
            ]
        },
    }
    once = migrate_v115_to_v116(old)
    assert once == migrate_v115_to_v116(once)


def test_removed_values_are_written_to_the_snapshot(_isolated) -> None:
    backup_dir = _isolated
    migrate_v115_to_v116(
        {
            "version": "0.11.5",
            "models": {
                "registry": [
                    _entry(
                        "gw",
                        use_system_proxy=True,
                        balance_query_hint="GET https://example.test/balance",
                        pricing={"billing_metric": "tokens"},
                    )
                ]
            },
        }
    )
    snapshot = backup_dir / "model_prune_0.11.6.json"
    assert snapshot.is_file()
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert payload["version"] == "0.11.6"
    assert payload["created_at"]
    entry = payload["entries"][0]
    assert entry["model_ref"] == "gw"
    assert entry["removed"] == {
        "pricing.billing_metric": "tokens",
        "use_system_proxy": True,
        "balance_query_hint": "GET https://example.test/balance",
    }


def test_no_snapshot_when_nothing_is_removed(_isolated) -> None:
    backup_dir = _isolated
    migrate_v115_to_v116(
        {"version": "0.11.5", "models": {"registry": [_entry("native", provider="DeepSeek")]}}
    )
    assert not (backup_dir / "model_prune_0.11.6.json").exists()


def test_second_run_does_not_rewrite_the_snapshot(_isolated) -> None:
    """幂等：再跑一次没有可删内容，就不该覆盖快照。"""
    backup_dir = _isolated
    old = {
        "version": "0.11.5",
        "models": {"registry": [_entry("gw", use_system_proxy=False)]},
    }
    once = migrate_v115_to_v116(old)
    snapshot = backup_dir / "model_prune_0.11.6.json"
    first = snapshot.read_text(encoding="utf-8")
    migrate_v115_to_v116(once)
    assert snapshot.read_text(encoding="utf-8") == first


def test_other_sections_are_preserved() -> None:
    old = {
        "version": "0.11.5",
        "bot": {"account": 10001},
        "models": {
            "registry": [_entry("gw", use_system_proxy=True)],
            "assignments": {"primary_chat_model": "gw"},
            "custom": {"keep": True},
        },
    }
    new = migrate_v115_to_v116(old)
    assert new["version"] == "0.11.6"
    assert new["bot"] == {"account": 10001}
    assert new["models"]["assignments"] == {"primary_chat_model": "gw"}
    assert new["models"]["custom"] == {"keep": True}
    assert "use_system_proxy" not in new["models"]["registry"][0]


def test_unrecognised_shapes_are_kept() -> None:
    assert migrate_v115_to_v116({"version": "0.11.5", "models": "oops"})["models"] == "oops"
    kept = {"registry": "oops", "assignments": {}}
    assert migrate_v115_to_v116({"version": "0.11.5", "models": kept})["models"] == kept
    mixed = {"registry": [{"model_ref": "gw", "provider": "magpie", "use_system_proxy": True}, "keep-me"]}
    result = migrate_v115_to_v116({"version": "0.11.5", "models": mixed})
    assert result["models"]["registry"][1] == "keep-me"
    assert "use_system_proxy" not in result["models"]["registry"][0]
    # pricing 不是表：原样保留，不做猜测
    entry = {"model_ref": "gw", "provider": "magpie", "pricing": "oops", "use_system_proxy": True}
    migrated = _migrate(entry)
    assert migrated["pricing"] == "oops"
    assert "use_system_proxy" not in migrated


def test_missing_models_section_is_fine() -> None:
    assert migrate_v115_to_v116({"version": "0.11.5", "bot": {"account": 1}}) == {
        "version": "0.11.6",
        "bot": {"account": 1},
    }


# ----------------------------------------------------------------------
# Config.load 端到端
# ----------------------------------------------------------------------


def test_load_upgrades_v115_config_and_prunes_magpie_fields(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OpenAI_URL", raising=False)
    for key, value in _DEEPSEEK_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("neobot_app.config.loader.manager.backup_config", lambda *a, **k: None)
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        'version = "0.11.5"\n'
        "[bot]\naccount = 10001\n\n"
        "[[models.registry]]\n"
        'model_ref = "flash"\n'
        'provider = "DeepSeek"\n'
        'model_name = "deepseek-flash"\n'
        "use_system_proxy = true\n"
        'balance_query_hint = "GET https://api.deepseek.com/user/balance"\n'
        "[models.registry.pricing]\n"
        "input_price_per_mtokens = 2.0\n"
        'billing_metric = "tokens"\n'
        "\n"
        "[[models.registry]]\n"
        'model_ref = "gw"\n'
        'provider = "magpie"\n'
        'model_name = "deepseek/deepseek-flash"\n'
        "use_system_proxy = true\n"
        'balance_query_hint = "hint"\n'
        "[models.registry.pricing]\n"
        'billing_metric = "tokens"\n'
        "\n[models.assignments]\n"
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

    assert config.version == "0.11.8"
    raw = cfg_path.read_text(encoding="utf-8")
    assert 'version = "0.11.8"' in raw
    # schema 已没有 billing_metric：留下来会让面板整份保存被「未知配置项」拦下
    assert "billing_metric" not in raw

    library = config.models.by_ref()
    # 原生条目：两个开关都还在（Clash / 余额查询对它真生效）
    assert library["flash"].use_system_proxy is True
    assert library["flash"].balance_query_hint == "GET https://api.deepseek.com/user/balance"
    # Magpie 条目：字段没了，落盘文本里也没有
    assert "balance_query_hint" not in raw.split('model_ref = "gw"')[1]
    gw_section = raw.split('model_ref = "gw"')[1].split("[[models.registry]]")[0]
    assert "use_system_proxy" not in gw_section
    assert "billing_metric" not in gw_section
