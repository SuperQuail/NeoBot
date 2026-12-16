"""按需加载技能激活清单的跨管线记忆（进程内注册表）与恢复通路。

背景：`SkillToolActivation._activated` 挂在每个管线新建的 executor 上，管线重建
（群聊静默超时 / 新事件）后激活清单清零 → 模型可见的 tools 数组从「基础集 +
已加载技能工具」退回「基础集」，请求的 tools 段变化会打破前缀缓存，模型还得
重新 `skills__load_tools`。这里覆盖注册表本身与「恢复后真的进了 executor」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from neobot_app.reply.orchestrator_parts import skill_activation_state as state
from neobot_app.reply.orchestrator_parts.skill_activation_state import (
    MAX_REMEMBERED_SESSIONS,
    clear_all,
    forget_skill_activation,
    remember_skill_activation,
    restore_skill_activation,
)


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    """注册表是模块级全局状态，逐用例隔离，避免串味。"""
    clear_all()
    yield
    clear_all()


# ── 注册表本身 ────────────────────────────────────────────────────


def test_remember_then_restore() -> None:
    remember_skill_activation("group:1", ["minigame_bottle"])

    assert restore_skill_activation("group:1") == ["minigame_bottle"]
    # 别的会话不受影响
    assert restore_skill_activation("group:2") == []


def test_restore_unknown_session_is_empty() -> None:
    assert restore_skill_activation("never-seen") == []
    assert restore_skill_activation("") == []


def test_names_are_stripped_deduplicated_and_sorted() -> None:
    remember_skill_activation(
        "group:1",
        ["  minigame_bottle ", "minigame_base", "", "   ", "minigame_base", "minigame_bottle"],
    )

    assert restore_skill_activation("group:1") == ["minigame_base", "minigame_bottle"]


def test_remember_empty_list_drops_the_session() -> None:
    remember_skill_activation("group:1", ["minigame_bottle"])
    assert restore_skill_activation("group:1") == ["minigame_bottle"]

    # 去空白后为空 → 该会话的记录应当消失（无需恢复）
    remember_skill_activation("group:1", ["", "  ", "\t"])

    assert restore_skill_activation("group:1") == []
    assert "group:1" not in state._ACTIVATED_BY_SESSION


def test_remember_overwrites_previous_names() -> None:
    remember_skill_activation("group:1", ["a", "b"])
    remember_skill_activation("group:1", ["b", "c"])

    assert restore_skill_activation("group:1") == ["b", "c"]


def test_forget_removes_only_that_session() -> None:
    remember_skill_activation("group:1", ["a"])
    remember_skill_activation("group:2", ["b"])

    forget_skill_activation("group:1")

    assert restore_skill_activation("group:1") == []
    assert restore_skill_activation("group:2") == ["b"]


def test_forget_unknown_session_is_a_noop() -> None:
    forget_skill_activation("never-seen")
    forget_skill_activation("")
    assert restore_skill_activation("never-seen") == []


def test_restore_returns_a_copy() -> None:
    remember_skill_activation("group:1", ["a"])
    restored = restore_skill_activation("group:1")
    restored.append("injected")

    assert restore_skill_activation("group:1") == ["a"]


def test_clear_all_empties_the_registry() -> None:
    remember_skill_activation("group:1", ["a"])
    remember_skill_activation("group:2", ["b"])

    clear_all()

    assert restore_skill_activation("group:1") == []
    assert restore_skill_activation("group:2") == []


def test_oldest_session_is_evicted_beyond_capacity() -> None:
    for index in range(MAX_REMEMBERED_SESSIONS):
        remember_skill_activation(f"group:{index}", [f"skill{index}"])

    assert len(state._ACTIVATED_BY_SESSION) == MAX_REMEMBERED_SESSIONS

    remember_skill_activation("group:overflow", ["overflow"])

    assert len(state._ACTIVATED_BY_SESSION) == MAX_REMEMBERED_SESSIONS
    # 最旧的会话被淘汰，最新的与会话数上限内的其余记录仍在
    assert restore_skill_activation("group:0") == []
    assert restore_skill_activation("group:1") == ["skill1"]
    assert restore_skill_activation("group:overflow") == ["overflow"]


def test_remember_moves_key_to_the_end_so_recent_sessions_survive() -> None:
    for index in range(MAX_REMEMBERED_SESSIONS):
        remember_skill_activation(f"group:{index}", ["x"])
    # 刷新最旧的会话：它变成「最近使用」，不该再是淘汰目标
    remember_skill_activation("group:0", ["x"])

    remember_skill_activation("group:overflow", ["y"])

    assert restore_skill_activation("group:0") == ["x"]
    assert restore_skill_activation("group:1") == []


# ── 恢复通路：记住的名字会经 preactivate_skills 进入新 executor ──


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []

    def debug(self, message: str, **kw: Any) -> None:
        pass

    def info(self, message: str, **kw: Any) -> None:
        self.infos.append(message)

    def warning(self, message: str, **kw: Any) -> None:
        pass

    def error(self, message: str, **kw: Any) -> None:
        pass

    def exception(self, message: str, **kw: Any) -> None:
        pass


async def _build_minigame_skill_manager(tmp_path: Path) -> Any:
    """把 minigame 插件按玩法的技能包注册进真实 SkillManager。"""
    from neobot_app.builtin_plugins import minigame as minigame_plugin
    from neobot_app.skills.base import SkillManager
    from neobot_modloader import PluginHostFacade, RuntimePluginContext
    from neobot_modloader.plugins.tools import bind_tools

    manager = SkillManager(eager_tool_skills=set())
    ctx = RuntimePluginContext(
        plugin_name="minigame",
        plugin_dir=Path(tmp_path),
        data_dir=Path(tmp_path) / "data",
        config={},
        logger=_RecordingLogger(),
        adapter=object(),
        host=PluginHostFacade(skills=manager),
        record_skill_cleanup=lambda _cleanup: None,
    )
    await bind_tools(minigame_plugin.plugin, minigame_plugin.plugin._tool_registrations, ctx)
    return manager


def _tool_names(executor: Any) -> set[str]:
    return {tool["function"]["name"] for tool in executor.definitions()}


async def test_restored_names_land_in_a_fresh_executor(tmp_path: Path) -> None:
    """管线重建：新 executor 从记忆里恢复上一轮的激活清单，工具数组不抖动。"""
    from neobot_app.reply.tools import build_reply_toolset

    manager = await _build_minigame_skill_manager(tmp_path)

    # 上一条管线：模型按需加载了漂流瓶技能
    previous = build_reply_toolset(skill_manager=manager)
    loaded = previous.executor.preactivate_skills(("minigame_bottle",))
    assert loaded == ["minigame_bottle"]
    remember_skill_activation("group:888888", previous.executor.activated_skill_names())

    # 新管线：新 executor 起初没有任何激活，恢复后工具表与上一轮一致
    rebuilt = build_reply_toolset(skill_manager=manager)
    assert rebuilt.executor.activated_skill_names() == []
    assert "minigame__bottle_write" not in _tool_names(rebuilt.executor)

    restored = restore_skill_activation("group:888888")
    assert restored == ["minigame_bottle"]
    assert rebuilt.executor.preactivate_skills(restored) == ["minigame_bottle"]

    names = _tool_names(rebuilt.executor)
    assert names == _tool_names(previous.executor)
    assert "minigame__bottle_write" in names
    # 没加载过的玩法仍不在表里（恢复不等于全量放开）
    assert "minigame__chengyu_submit" not in names


async def test_restore_is_idempotent_with_preactivate(tmp_path: Path) -> None:
    """event.preactivate 与恢复名单可并存：preactivate_skills 内部幂等。"""
    from neobot_app.reply.tools import build_reply_toolset

    manager = await _build_minigame_skill_manager(tmp_path)
    remember_skill_activation("group:888888", ["minigame_bottle", "minigame_base"])

    rebuilt = build_reply_toolset(skill_manager=manager)
    # 本轮显式预激活（与恢复名单重叠）
    assert rebuilt.executor.preactivate_skills(("minigame_base",)) == ["minigame_base"]
    # 再叠加恢复名单：结果仍是两者并集，不重复、不报错
    assert rebuilt.executor.preactivate_skills(
        restore_skill_activation("group:888888")
    ) == ["minigame_base", "minigame_bottle"]
    assert "minigame__bottle_write" in _tool_names(rebuilt.executor)


async def test_forgotten_session_is_not_restored(tmp_path: Path) -> None:
    """上下文被压缩重写后记忆被丢弃，新管线不再恢复旧激活清单。"""
    from neobot_app.reply.tools import build_reply_toolset

    manager = await _build_minigame_skill_manager(tmp_path)
    remember_skill_activation("group:888888", ["minigame_bottle"])
    forget_skill_activation("group:888888")

    rebuilt = build_reply_toolset(skill_manager=manager)
    restored = restore_skill_activation("group:888888")
    assert restored == []
    if restored:
        rebuilt.executor.preactivate_skills(restored)

    assert rebuilt.executor.activated_skill_names() == []
    assert "minigame__bottle_write" not in _tool_names(rebuilt.executor)
