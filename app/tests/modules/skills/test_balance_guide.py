"""余额查询技能：文档生成与注册。"""

from __future__ import annotations

from pathlib import Path

from neobot_app.config.schemas.bot import BotConfig
from neobot_app.skills.balance_guide import (
    NO_HINT_NOTE,
    _DOCUMENT_HEADING,
    _legacy_frontmatter,
    balance_query_allowed_hosts,
    balance_query_hint_count,
    build_balance_query_document,
    sync_balance_query_skill,
)


class FakeRegistry:
    def __init__(self) -> None:
        self.registered: dict[str, list] = {}

    def unregister_owner(self, owner: str) -> list[str]:
        return self.registered.pop(owner, [])

    def register_many(self, owner: str, skills: list) -> None:
        self.registered[owner] = list(skills)


def test_document_only_lists_models_with_hint() -> None:
    config = BotConfig()
    primary = config.models.get("deepseek-flash")
    assert primary is not None
    primary.balance_query_hint = "GET https://api.example.com/user/balance，Authorization: Bearer <key>"

    document, count = build_balance_query_document(config)

    assert count == 1
    # 余额提示属于模型本身，文档按模型 key 列出
    assert "## deepseek-flash" in document
    assert "https://api.example.com/user/balance" in document
    # 未配置提示的模型不出现在文档里
    assert "deepseek-flash-max" not in document
    assert document.rstrip().endswith(NO_HINT_NOTE)


def test_document_without_any_hint_still_contains_note() -> None:
    document, count = build_balance_query_document(BotConfig())

    assert count == 0
    assert NO_HINT_NOTE in document
    assert document.rstrip().endswith(NO_HINT_NOTE)


def test_sync_writes_file_and_registers_skill(tmp_path: Path) -> None:
    config = BotConfig()
    # 走 assignments 取「当前视觉模型」，别写死引用名：
    # 出厂默认从 qwen3-vl-8b 改成 deepseek-flash-high 后，写死就会挂。
    vision = config.models.get(config.models.assignments.vision_model)
    assert vision is not None
    vision.balance_query_hint = "GET https://vision.example.com/balance"
    registry = FakeRegistry()

    ok = sync_balance_query_skill(
        registry=registry, data_dir=tmp_path, config=config, logger=None
    )

    assert ok is True
    skill_path = tmp_path / "skills" / "balance-query" / "SKILL.md"
    assert skill_path.is_file()
    raw = skill_path.read_text(encoding="utf-8")
    assert raw.startswith("---\nname: balance-query\n")
    assert "GET https://vision.example.com/balance" in raw

    entries = registry.registered["balance"]
    assert len(entries) == 1
    assert entries[0].name == "balance-query"
    assert entries[0].path == skill_path


def test_sync_without_hint_removes_stale_skill(tmp_path: Path) -> None:
    # 升级前落盘的旧版生成文件没有指纹，仍应当被清理。
    skill_path = _write_skill_md(tmp_path)
    registry = FakeRegistry()
    registry.registered["balance"] = [object()]

    ok = sync_balance_query_skill(
        registry=registry, data_dir=tmp_path, config=BotConfig(), logger=None
    )

    assert ok is False
    assert not skill_path.exists()
    assert "balance" not in registry.registered


def test_sync_with_hint_but_no_url_does_not_register(tmp_path: Path) -> None:
    config = BotConfig()
    model = config.models.get("deepseek-flash")
    assert model is not None
    model.balance_query_hint = "登录供应商后台查看余额"
    registry = FakeRegistry()

    ok = sync_balance_query_skill(
        registry=registry, data_dir=tmp_path, config=config, logger=None
    )

    assert ok is False
    assert not (tmp_path / "skills" / "balance-query" / "SKILL.md").exists()
    assert registry.registered == {}


def test_allowed_hosts_are_extracted_from_hints() -> None:
    config = BotConfig()
    first = config.models.get("deepseek-flash")
    second = config.models.get("deepseek-flash-high")
    assert first is not None and second is not None
    first.balance_query_hint = "GET https://api.example.com/v1/balance，Bearer <key>"
    second.balance_query_hint = (
        "POST https://billing.example.com:8443/query。"
        "备用 https://API.EXAMPLE.COM/v1/usage"
    )

    hosts = balance_query_allowed_hosts(config)

    assert hosts == {"api.example.com", "billing.example.com"}
    assert balance_query_hint_count(config) == 2


def _write_skill_md(root: Path, body: str = "") -> Path:
    """按旧版本的写法落盘一份 SKILL.md（没有指纹标记）。"""
    skill_dir = root / "skills" / "balance-query"
    skill_dir.mkdir(parents=True)
    path = skill_dir / "SKILL.md"
    path.write_text(
        _legacy_frontmatter() + (body or f"{_DOCUMENT_HEADING}\n\n旧文档\n"),
        encoding="utf-8",
    )
    return path


def test_sync_removes_discovered_bare_name(tmp_path: Path) -> None:
    """discover() 以裸名加载过旧 SKILL.md，禁用后必须一并清掉。"""
    from neobot_chat.skills import SkillRegistry

    path = _write_skill_md(tmp_path)
    registry = SkillRegistry(root=tmp_path / "skills").discover()
    assert "balance-query" in registry.skills

    ok = sync_balance_query_skill(
        registry=registry, data_dir=tmp_path, config=BotConfig(), logger=None
    )

    assert ok is False
    assert registry.skills == {}
    assert not path.exists()


def test_sync_with_hint_replaces_bare_name_with_owner_entry(tmp_path: Path) -> None:
    from neobot_chat.skills import SkillRegistry

    _write_skill_md(tmp_path)
    registry = SkillRegistry(root=tmp_path / "skills").discover()
    config = BotConfig()
    model = config.models.get("deepseek-flash")
    assert model is not None
    model.balance_query_hint = "GET https://api.example.com/balance"

    ok = sync_balance_query_skill(
        registry=registry, data_dir=tmp_path, config=config, logger=None
    )

    assert ok is True
    assert set(registry.skills) == {"balance:balance-query"}
