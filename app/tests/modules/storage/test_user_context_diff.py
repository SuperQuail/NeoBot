"""用户档案/好感度周期 diff 与好感度搜索工具测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest_asyncio

from neobot_app.reply.orchestrator_parts.agent_state import AgentLoopState
from neobot_app.reply.orchestrator_parts.user_context_diff import (
    USER_CONTEXT_DIFF_INTERVAL_SECONDS,
    UserContextDiffMixin,
)
from neobot_app.skills.favorability import FavorabilitySkill
from neobot_app.user_profiles import UserProfileService
from neobot_storage.engine import create_engine, sqlite_url
from neobot_storage.models import UserData
from neobot_storage.uow import make_uow_factory


class FakeArchive:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    async def get(self, table: str, key: str):
        value = self.values.get((table, key))
        return SimpleNamespace(value=value) if value is not None else None


@pytest_asyncio.fixture
async def profile_env(tmp_path):
    engine = create_engine(sqlite_url(tmp_path / "profiles.sqlite3"))
    async with engine.begin() as connection:
        await connection.run_sync(UserData.__table__.create)
    factory = make_uow_factory(engine)
    archive = FakeArchive()
    service = UserProfileService(
        SimpleNamespace(), factory, SimpleNamespace(), archive_memory_service=archive
    )
    try:
        yield service, factory, archive
    finally:
        await engine.dispose()


async def _upsert(service: UserProfileService, user_id: str, **fields) -> None:
    async with service._uow_factory() as uow:
        await uow.profiles.upsert_user(user_id, **fields)
        await uow.commit()


async def test_search_favorability_matches_nickname_qq_openid(profile_env):
    service, _, _ = profile_env
    await _upsert(
        service, "12345", nick_name="小明", remark="老同学", favorability=350
    )
    await _upsert(
        service, "openid-abc", nick_name="小红", long_nick="签名里的阿明", favorability=-20
    )
    skill = FavorabilitySkill(profile_service=service)

    assert {tool["function"]["name"] for tool in skill.get_tools()} == {
        "search_favorability", "update_favorability"
    }
    for query in ("小明", "老同学", "12345", "openid-abc", "小红"):
        result = json.loads(await skill.execute("search_favorability", {"query": query}))
        assert result["ok"] is True, query
        assert result["count"] >= 1, query

    by_name = json.loads(await skill.execute("search_favorability", {"query": "小明"}))
    item = by_name["results"][0]
    assert item["user_id"] == "12345"
    assert item["favorability"] == 350
    assert item["label"] == "朋友"
    assert item["nick_name"] == "小明"

    by_openid = json.loads(await skill.execute("search_favorability", {"query": "openid-abc"}))
    assert by_openid["results"][0]["favorability"] == -20
    assert by_openid["results"][0]["label"] == "普通网友"

    missing = json.loads(await skill.execute("search_favorability", {}))
    assert missing["ok"] is False


async def test_search_tool_available_when_favorability_change_disabled(profile_env):
    service, _, _ = profile_env
    skill = FavorabilitySkill(profile_service=service, max_change=0)
    names = {tool["function"]["name"] for tool in skill.get_tools()}
    assert names == {"search_favorability"}


async def test_diff_detects_favorability_profile_and_archive_changes(profile_env):
    service, _, archive = profile_env
    await _upsert(service, "12345", nick_name="小明", profile="喜欢猫", favorability=10)
    archive.values[("user_profile", "12345")] = "旧档案"

    snapshot = await service.capture_injected_user_snapshot(
        "private", "12345", include_group_archives=True
    )
    assert snapshot["12345"]["favorability"] == 10
    lines, updated = await service.diff_injected_user_snapshot(snapshot)
    assert lines == []
    assert updated["12345"]["profile_hash"] == snapshot["12345"]["profile_hash"]

    await _upsert(
        service, "12345", nick_name="小明", profile="喜欢狗", favorability=350
    )
    archive.values[("user_profile", "12345")] = "新档案"
    lines, updated = await service.diff_injected_user_snapshot(snapshot)
    joined = "\n".join(lines)
    assert "好感度已从 普通网友(10) 更新为 朋友(350)" in joined
    assert "user_profile__read_user_info" in joined
    assert "archive_crud__read_archive" in joined
    assert updated["12345"]["favorability"] == 350
    assert updated["12345"]["profile_hash"] != snapshot["12345"]["profile_hash"]

    lines_again, _ = await service.diff_injected_user_snapshot(updated)
    assert lines_again == []


async def test_group_snapshot_does_not_track_archives_unless_enabled(profile_env):
    service, _, archive = profile_env
    await _upsert(service, "12345", nick_name="小明", profile="旧印象", favorability=0)
    archive.values[("user_profile", "12345")] = "旧档案"

    class Queue:
        def get_recent_messages(self, key, window):
            return [SimpleNamespace(user_id="12345")]

        def get_recent_sender_ids(self, key, window):
            return []

    snapshot = await service.capture_injected_user_snapshot(
        "group", "888", message_queue=Queue(), include_group_archives=False
    )
    assert set(snapshot) == {"12345"}
    archive.values[("user_profile", "12345")] = "新档案"
    lines, updated = await service.diff_injected_user_snapshot(snapshot)
    assert lines == []
    await _upsert(service, "12345", profile="新印象", favorability=5)
    lines, updated = await service.diff_injected_user_snapshot(updated)
    joined = "\n".join(lines)
    assert "user_profile__read_user_info" in joined
    assert "好感度已从 普通网友(0) 更新为 普通网友(5)" in joined
    assert "archive_crud__read_archive" not in joined


async def test_orchestrator_two_hour_diff_injects_update_block(profile_env):
    service, _, archive = profile_env
    await _upsert(service, "12345", nick_name="小明", profile="旧印象", favorability=0)
    archive.values[("user_profile", "12345")] = "旧档案"

    class Dummy(UserContextDiffMixin):
        def __init__(self) -> None:
            self._prompt_builder = SimpleNamespace(_profile_service=service)
            self._logger = SimpleNamespace(warning=lambda *a, **kw: None)
            self.debug_calls = []

        def _inject_member_archives(self):
            return False

        def _record_debug(self, *args, **kwargs):
            self.debug_calls.append((args, kwargs))

    event = SimpleNamespace(conversation_ref=SimpleNamespace(kind="private"))
    state = AgentLoopState(is_group=False)
    dummy = Dummy()
    await dummy._init_user_context_snapshot(event, None, "12345", state, now=1000.0)
    assert state.user_profile_snapshot["12345"]["favorability"] == 0
    assert await dummy._user_context_diff_dynamic(event, "12345", state, now=1000.0 + 60) == {}

    await _upsert(service, "12345", profile="新印象", favorability=350)
    archive.values[("user_profile", "12345")] = "新档案"
    dynamic = await dummy._user_context_diff_dynamic(
        event,
        "12345",
        state,
        now=1000.0 + USER_CONTEXT_DIFF_INTERVAL_SECONDS,
    )
    text = dynamic["user_context_update_text"]
    assert "<用户信息更新>" in text
    assert "好感度已从 普通网友(0) 更新为 朋友(350)" in text
    assert "user_profile__read_user_info" in text
    assert "archive_crud__read_archive" in text
    assert state.user_profile_diff_checked_at == 1000.0 + USER_CONTEXT_DIFF_INTERVAL_SECONDS

    assert await dummy._user_context_diff_dynamic(
        event, "12345", state, now=1000.0 + USER_CONTEXT_DIFF_INTERVAL_SECONDS + 10
    ) == {}
