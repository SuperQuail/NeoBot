"""未配置 hint 时的清理必须只删「本模块生成且未被改动」的 SKILL.md。

issue #381：注册门禁收紧后新增了删除 data/skills/balance-query/SKILL.md 的行为，
不能顺手把用户自己写/改过的文件一起删掉。
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from neobot_app.skills.balance_guide import (
    SKILL_DIR_NAME,
    _is_generated_skill_file,
    sync_balance_query_skill,
)


def _config_without_hint() -> SimpleNamespace:
    return SimpleNamespace(models=SimpleNamespace(iter_definitions=lambda: []))


def _config_with_hint(url: str) -> SimpleNamespace:
    model = SimpleNamespace(
        provider="openai",
        model_name="gpt-4o",
        display_name="主模型",
        balance_query_hint=f"GET {url} 带 Authorization",
    )
    return SimpleNamespace(models=SimpleNamespace(iter_definitions=lambda: [("main", model)]))


def _skill_path(tmp_path: Path) -> Path:
    return Path(tmp_path) / "skills" / SKILL_DIR_NAME / "SKILL.md"


def test_generated_file_is_removed_when_hints_disappear(tmp_path: Path) -> None:
    assert sync_balance_query_skill(
        registry=None,
        data_dir=tmp_path,
        config=_config_with_hint("https://api.example.com/balance"),
    )
    skill_path = _skill_path(tmp_path)
    assert skill_path.exists()
    assert _is_generated_skill_file(skill_path)

    assert not sync_balance_query_skill(
        registry=None, data_dir=tmp_path, config=_config_without_hint()
    )
    assert not skill_path.exists()


def test_user_written_file_is_kept(tmp_path: Path) -> None:
    skill_path = _skill_path(tmp_path)
    skill_path.parent.mkdir(parents=True)
    user_text = "---\nname: balance-query\ndescription: 我自己的余额查询笔记\n---\n\n随便记点东西\n"
    skill_path.write_text(user_text, encoding="utf-8")

    assert not sync_balance_query_skill(
        registry=None, data_dir=tmp_path, config=_config_without_hint()
    )
    assert skill_path.read_text(encoding="utf-8") == user_text


def test_user_modified_generated_file_is_kept(tmp_path: Path) -> None:
    assert sync_balance_query_skill(
        registry=None,
        data_dir=tmp_path,
        config=_config_with_hint("https://api.example.com/balance"),
    )
    skill_path = _skill_path(tmp_path)
    edited = skill_path.read_text(encoding="utf-8") + "\n我手动补充的一行说明\n"
    skill_path.write_text(edited, encoding="utf-8")

    assert not _is_generated_skill_file(skill_path)
    assert not sync_balance_query_skill(
        registry=None, data_dir=tmp_path, config=_config_without_hint()
    )
    assert skill_path.read_text(encoding="utf-8") == edited


def test_logs_when_keeping_user_file(tmp_path: Path, caplog) -> None:
    skill_path = _skill_path(tmp_path)
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("用户内容", encoding="utf-8")

    with caplog.at_level(logging.INFO):
        sync_balance_query_skill(
            registry=None,
            data_dir=tmp_path,
            config=_config_without_hint(),
            logger=logging.getLogger("test.balance_removal"),
        )
    assert skill_path.exists()
