"""0.11.6 -> 0.11.7：删除管线寿命 / 历史总结改造后失效的 [chat] 配置键。

被删的 8 个键（上一轮把「按回复次数销毁管线」换成「一直挂起到静默超时」后就没有
读者了，成本续用判定与配套的 CacheCalculator 也一并删除；历史总结改成语义
「保留最近 N 条、销毁时压掉更早的全部」后，阈值 + 比例这套切分法同样失效；
私聊不再维护 token 预算守卫，`private_chat_max_tokens` 也一并删除）：

- ``group_chat_reply_lifespan``
- ``cost_pipeline_enabled`` / ``cost_pipeline_threshold``
- ``cache_retention_seconds`` / ``cache_hit_price_difference``
- ``history_compaction_threshold_messages`` / ``history_compaction_ratio``
  （由 ``history_compaction_keep_messages`` 取代）

被删值写进 ``config_backup/retired_config_0.11.7.json``；迁移幂等，``[chat]`` 缺失或
形态不可识别时原样保留。schema 已没有这些字段，留在文件里会让配置页保存被
「未知配置项」拦下，所以 Config.load 端到端也要验一遍。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from neobot_app.config.loader.manager import Config
from neobot_app.config.migrations import (
    _RETIRED_CHAT_KEYS_V117,
    migrate_v116_to_v117,
)
from neobot_app.config.schemas.bot import BotConfig
from neobot_chat import get_model_registry

_DEEPSEEK_KEYS = {
    "DeepSeek_URL": "https://api.deepseek.com",
    "DeepSeek_APIKey": "sk-deepseek-test",
}

_RETIRED = (
    "group_chat_reply_lifespan",
    "cost_pipeline_enabled",
    "cost_pipeline_threshold",
    "cache_retention_seconds",
    "cache_hit_price_difference",
    "history_compaction_threshold_messages",
    "history_compaction_ratio",
    "private_chat_max_tokens",
)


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


def _old_chat(**extra: Any) -> dict[str, Any]:
    chat: dict[str, Any] = {
        "reply_mode": "agent",
        "group_chat_reply_lifespan": 5,
        "cost_pipeline_enabled": True,
        "cost_pipeline_threshold": 20,
        "cache_retention_seconds": 1800,
        "cache_hit_price_difference": 120,
        "history_compaction_threshold_messages": 500,
        "history_compaction_ratio": 0.6,
        "private_chat_max_tokens": 250000,
        "group_chat_suspend_wait_seconds": 14400,
    }
    chat.update(extra)
    return chat


# ----------------------------------------------------------------------
# 删除规则
# ----------------------------------------------------------------------


def test_the_seven_retired_keys_are_removed() -> None:
    new = migrate_v116_to_v117({"version": "0.11.6", "chat": _old_chat()})

    assert new["version"] == "0.11.7"
    for name in _RETIRED:
        assert name not in new["chat"]
    # 没有失效的键一个都不能动
    assert new["chat"]["reply_mode"] == "agent"
    assert new["chat"]["group_chat_suspend_wait_seconds"] == 14400


def test_retired_key_list_is_exactly_the_documented_eight() -> None:
    assert set(_RETIRED_CHAT_KEYS_V117) == set(_RETIRED)


def test_other_sections_are_preserved() -> None:
    old = {
        "version": "0.11.6",
        "bot": {"account": 10001},
        "chat": _old_chat(),
        "models": {"registry": [], "assignments": {}},
    }
    new = migrate_v116_to_v117(old)

    assert new["bot"] == {"account": 10001}
    assert new["models"] == {"registry": [], "assignments": {}}


def test_partial_config_only_drops_present_keys() -> None:
    new = migrate_v116_to_v117(
        {"version": "0.11.6", "chat": {"reply_mode": "common", "cost_pipeline_enabled": False}}
    )

    assert new["chat"] == {"reply_mode": "common"}


def test_chat_without_retired_keys_is_untouched() -> None:
    chat = {"reply_mode": "agent", "group_chat_suspend_wait_seconds": 3600}
    new = migrate_v116_to_v117({"version": "0.11.6", "chat": dict(chat)})

    assert new["chat"] == chat
    assert new["version"] == "0.11.7"


# ----------------------------------------------------------------------
# 幂等 / 形态不可识别 / 备份
# ----------------------------------------------------------------------


def test_migration_is_idempotent() -> None:
    once = migrate_v116_to_v117({"version": "0.11.6", "chat": _old_chat()})
    assert once == migrate_v116_to_v117(once)


def test_missing_chat_section_is_fine() -> None:
    assert migrate_v116_to_v117({"version": "0.11.6", "bot": {"account": 1}}) == {
        "version": "0.11.7",
        "bot": {"account": 1},
    }


@pytest.mark.parametrize("chat", ["oops", 42, ["list"]])
def test_unrecognised_chat_shape_is_kept(chat: Any) -> None:
    """形态不可识别：原样保留，迁移只负责能看懂的部分。"""
    new = migrate_v116_to_v117({"version": "0.11.6", "chat": chat})

    assert new["chat"] == chat
    assert new["version"] == "0.11.7"


def test_removed_values_are_written_to_the_snapshot(_isolated) -> None:
    backup_dir = _isolated
    migrate_v116_to_v117({"version": "0.11.6", "chat": _old_chat()})

    snapshot = backup_dir / "retired_config_0.11.7.json"
    assert snapshot.is_file()
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert payload["version"] == "0.11.7"
    assert payload["section"] == "chat"
    assert payload["created_at"]
    assert payload["removed"] == {
        "group_chat_reply_lifespan": 5,
        "cost_pipeline_enabled": True,
        "cost_pipeline_threshold": 20,
        "cache_retention_seconds": 1800,
        "cache_hit_price_difference": 120,
        "history_compaction_threshold_messages": 500,
        "history_compaction_ratio": 0.6,
        "private_chat_max_tokens": 250000,
    }


def test_no_snapshot_when_nothing_is_removed(_isolated) -> None:
    backup_dir = _isolated
    migrate_v116_to_v117({"version": "0.11.6", "chat": {"reply_mode": "agent"}})

    assert not (backup_dir / "retired_config_0.11.7.json").exists()


def test_second_run_does_not_rewrite_the_snapshot(_isolated) -> None:
    """幂等：再跑一次没有可删内容，就不该覆盖快照。"""
    backup_dir = _isolated
    once = migrate_v116_to_v117({"version": "0.11.6", "chat": _old_chat()})
    snapshot = backup_dir / "retired_config_0.11.7.json"
    first = snapshot.read_text(encoding="utf-8")

    migrate_v116_to_v117(once)

    assert snapshot.read_text(encoding="utf-8") == first


# ----------------------------------------------------------------------
# schema 侧：这些键必须真的从 BotConfig 里消失
# ----------------------------------------------------------------------


@pytest.mark.parametrize("name", _RETIRED)
def test_retired_keys_are_gone_from_the_schema(name: str) -> None:
    assert not hasattr(BotConfig().chat, name)


def test_schema_version_is_0_11_7() -> None:
    assert BotConfig().version == "0.11.8"


def test_history_compaction_schema_uses_the_keep_messages_semantics() -> None:
    """新语义字段：只留 ``history_compaction_keep_messages``（默认 200）。"""
    chat = BotConfig().chat
    assert chat.history_compaction_keep_messages == 200
    assert chat.history_compaction_enabled is True
    assert chat.history_compaction_target_chars == 10000


# ----------------------------------------------------------------------
# Config.load 端到端
# ----------------------------------------------------------------------


def test_load_upgrades_v116_config_and_drops_retired_keys(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OpenAI_URL", raising=False)
    for key, value in _DEEPSEEK_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("neobot_app.config.loader.manager.backup_config", lambda *a, **k: None)
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        'version = "0.11.6"\n'
        "[bot]\naccount = 10001\n\n"
        "[chat]\n"
        "group_chat_reply_lifespan = 5\n"
        "cost_pipeline_enabled = true\n"
        "cost_pipeline_threshold = 20\n"
        "cache_retention_seconds = 1800\n"
        "cache_hit_price_difference = 120\n"
        'reply_mode = "agent"\n',
        encoding="utf-8",
    )

    config = Config.load(cfg_path, BotConfig)

    assert config.version == "0.11.8"
    raw = cfg_path.read_text(encoding="utf-8")
    assert 'version = "0.11.8"' in raw
    # schema 已没有这些键：留下来会让配置页整份保存被「未知配置项」拦下
    for name in _RETIRED:
        assert name not in raw
        assert not hasattr(config.chat, name)
    assert config.chat.reply_mode == "agent"


def test_load_rewrites_file_even_when_nothing_is_missing(monkeypatch, tmp_path) -> None:
    """纯删除型迁移：一个字段也不缺，也必须写回，才能把旧键从文件里删掉。"""
    monkeypatch.delenv("OpenAI_URL", raising=False)
    for key, value in _DEEPSEEK_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("neobot_app.config.loader.manager.backup_config", lambda *a, **k: None)
    cfg_path = tmp_path / "bot.toml"
    # 先用当前 schema 生成一份「字段齐全」的配置，再把它降级成 0.11.6 + 旧键
    Config.load(cfg_path, BotConfig)
    raw = cfg_path.read_text(encoding="utf-8")
    downgraded = raw.replace('version = "0.11.8"', 'version = "0.11.6"', 1)
    downgraded = downgraded.replace(
        "[chat]\n", "[chat]\ngroup_chat_reply_lifespan = 5\ncost_pipeline_threshold = 20\n", 1
    )
    cfg_path.write_text(downgraded, encoding="utf-8")
    assert "group_chat_reply_lifespan" in cfg_path.read_text(encoding="utf-8")

    config = Config.load(cfg_path, BotConfig)

    assert config.version == "0.11.8"
    rewritten = cfg_path.read_text(encoding="utf-8")
    assert "group_chat_reply_lifespan" not in rewritten
    assert "cost_pipeline_threshold" not in rewritten


def test_panel_validate_accepts_a_migrated_config(monkeypatch, tmp_path) -> None:
    """旧键被迁移删掉之后，配置页整份保存不会再被「未知配置项」拦下。"""
    from neobot_app.builtin_plugins.dashboard.config_parts.schema import _validate_payload

    monkeypatch.delenv("OpenAI_URL", raising=False)
    for key, value in _DEEPSEEK_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("neobot_app.config.loader.manager.backup_config", lambda *a, **k: None)
    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        'version = "0.11.6"\n'
        "[bot]\naccount = 10001\n\n"
        "[chat]\n"
        "group_chat_reply_lifespan = 5\n"
        "cache_retention_seconds = 1800\n",
        encoding="utf-8",
    )

    Config.load(cfg_path, BotConfig)

    import tomlkit

    payload = tomlkit.parse(cfg_path.read_text(encoding="utf-8")).unwrap()
    errors: list[dict[str, str]] = []
    _validate_payload(BotConfig, payload, "", errors)
    assert [item for item in errors if item["message"] == "未知配置项"] == []
