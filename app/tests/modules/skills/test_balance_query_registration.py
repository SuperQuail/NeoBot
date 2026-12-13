"""balance_query 注册门禁：只有用户配置了含 URL 的 hint 才出现在技能表里。"""

from __future__ import annotations

from neobot_app.config.schemas.bot import BotConfig
from neobot_app.skills import build_all_skills


def _config_with_hint(hint: str) -> BotConfig:
    config = BotConfig()
    model = config.models.get("deepseek-flash")
    assert model is not None
    model.balance_query_hint = hint
    return config


def test_no_hint_does_not_register_balance_query() -> None:
    manager = build_all_skills(config=BotConfig())

    assert manager.get("balance_query") is None


def test_hint_with_url_registers_and_limits_hosts() -> None:
    manager = build_all_skills(
        config=_config_with_hint("GET https://api.example.com/v1/balance")
    )

    skill = manager.get("balance_query")
    assert skill is not None
    assert skill._allowed_hosts == {"api.example.com"}
    assert manager.skill_tool_names("balance_query") == ["balance_query__http_request"]


def test_hint_without_url_does_not_register() -> None:
    manager = build_all_skills(config=_config_with_hint("登录供应商后台查看余额"))

    assert manager.get("balance_query") is None


def test_disabled_skills_still_wins() -> None:
    manager = build_all_skills(
        config=_config_with_hint("GET https://api.example.com/v1/balance"),
        disabled_skills=["balance_query"],
    )

    assert manager.get("balance_query") is None


def test_missing_config_does_not_register() -> None:
    manager = build_all_skills(config=None)

    assert manager.get("balance_query") is None


def test_refresh_updates_hosts_and_unregisters_when_hint_removed() -> None:
    from neobot_app.skills import refresh_balance_query_skill

    config = BotConfig()
    manager = build_all_skills(config=config)
    assert manager.get("balance_query") is None

    model = config.models.get("deepseek-flash")
    assert model is not None
    model.balance_query_hint = "GET https://api.example.com/balance"
    refresh_balance_query_skill(manager=manager, config=config)
    assert manager.get("balance_query")._allowed_hosts == {"api.example.com"}

    model.balance_query_hint = "GET https://billing.example.com/query"
    refresh_balance_query_skill(manager=manager, config=config)
    assert manager.get("balance_query")._allowed_hosts == {"billing.example.com"}

    model.balance_query_hint = ""
    refresh_balance_query_skill(manager=manager, config=config)
    assert manager.get("balance_query") is None
