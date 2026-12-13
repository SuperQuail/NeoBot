"""同群多个房间在命令、关键词和裁判工具入口按玩家分流。"""

import asyncio
import re

import pytest

from neobot_app.builtin_plugins.minigame.config import MinigameConfig
from test_minigame_plugin import OTHER, STRANGER, SUB, USER, FakeScreenshots, build, submit_idiom


@pytest.fixture
async def rooms(tmp_path):
    config = MinigameConfig(chengyu_target_min=2, chengyu_target_max=2)
    harness = await build(tmp_path, config=config, screenshots=FakeScreenshots())
    try:
        yield harness
    finally:
        await harness.close()


async def open_lobby(harness, leader):
    await harness.send("/mg 成语接龙 群友对弈", user_id=leader)
    invitation = harness.replies[-1]
    match = re.search(r"/mg 成语接龙 加入 ([a-zA-Z0-9]+)", invitation)
    assert match, invitation
    return match[1]


def keyword(harness, player):
    return harness.plugin.on_keyword(None, {"raw_message": "接龙：一见钟情", "user_id": player, "group_id": 888})


async def test_two_lobbies_choose_room_and_preserve_seats(rooms):
    first = await open_lobby(rooms, USER)
    second = await open_lobby(rooms, OTHER)
    assert first != second
    await rooms.send("/mg 成语接龙 加入", user_id=STRANGER)
    assert first in rooms.replies[-1] and second in rooms.replies[-1]
    await rooms.send(f"/mg 成语接龙 加入 {second}", user_id=USER)
    await rooms.send("/mg 成语接龙 开始", user_id=OTHER)
    assert "至少两名" in rooms.replies[-1]
    await rooms.send(f"/mg 成语接龙 加入 {second}", user_id=STRANGER, name="小林")
    await rooms.send("/mg 成语接龙 开始", user_id=OTHER)
    await rooms.send("/mg 成语接龙 开始", user_id=USER)
    assert "至少两名" in rooms.replies[-1]
    await rooms.send("/mg 成语接龙 加入", user_id=9999, name="阿青")
    await rooms.send("/mg 成语接龙 开始", user_id=USER)

    games = {str(game.started_by): game for game in rooms.plugin.chengyu_sessions["group:888"].values()}
    first_game, second_game = games[str(USER)], games[str(OTHER)]
    assert first_game.table.seats == (str(USER), "9999")
    assert second_game.table.seats == (str(OTHER), str(STRANGER))
    for player, own, foreign in [(USER, first_game, second_game), (OTHER, second_game, first_game)]:
        report = await rooms.send("/mg 接龙 一见钟情", user_id=player)
        assert own.session_id in report.background and foreign.session_id not in report.background
        guidance = keyword(rooms, player)
        assert own.session_id in guidance and foreign.session_id not in guidance
    outsider_guidance = keyword(rooms, 12345)
    assert all(game.session_id not in outsider_guidance for game in games.values())
    outsider = await rooms.send("/mg 接龙 一见钟情", user_id=12345)
    assert not outsider.background and len(rooms.plugin.chengyu_sessions["group:888"]) == 2
    await submit_idiom(rooms, "一见钟情", session_id=second_game.session_id, _requester_id=USER)
    assert not first_game.words and not second_game.words and await rooms.plugin.service.count_records() == 0

    await rooms.send(f"/mg 成语接龙 结束 {second}", user_id=USER)
    assert not first_game.finished and not second_game.finished
    await rooms.send("/mg stop", user_id=SUB)
    assert first in rooms.replies[-1] and second in rooms.replies[-1]
    await rooms.send(f"/mg 成语接龙 结束 {second}", user_id=SUB)
    assert second_game.finished and not first_game.finished
    assert rooms.only_chengyu_session() is first_game
    assert first_game.session_id in (await rooms.send("/mg 接龙 一见钟情", user_id=USER)).background


async def test_two_ai_players_can_score_the_same_words_independently(rooms):
    await asyncio.gather(*(rooms.send("/mg 接龙 AI对弈", user_id=player) for player in (USER, OTHER)))
    games = rooms.plugin.chengyu_sessions["group:888"]
    assert len(games) == 2
    for player in (USER, OTHER):
        report = await rooms.send("/mg 接龙 一见钟情", user_id=player)
        (session_id,) = (key for key in games if key in report.background)
        response = await submit_idiom(
            rooms, "一见钟情", ai_word="情投意合", session_id=session_id, _requester_id=player
        )
        assert "结果卡已发送" in response
        assert games[session_id].words == ["一见钟情", "情投意合"]
        assert await rooms.plugin.service.points(player) == 1
    assert await rooms.plugin.service.count_records() == 2


async def test_expired_ai_room_preserves_other_players_group_game(rooms):
    await rooms.send("/mg 成语接龙 AI对弈", user_id=USER)
    rooms.mono.advance(50)
    await open_lobby(rooms, OTHER)
    await rooms.send("/mg 成语接龙 加入", user_id=STRANGER)
    await rooms.send("/mg 成语接龙 开始", user_id=OTHER)
    rooms.mono.advance(11)
    report = await rooms.send("/mg 接龙 一见钟情", user_id=OTHER)
    group = rooms.only_chengyu_session()
    assert group.session_id in report.background
    assert rooms.plugin._closed_sessions[-1]["reason"] == "timeout"
    result = await submit_idiom(rooms, "一见钟情", session_id=group.session_id, _requester_id=OTHER)
    assert "已记录" in result and group.words == ["一见钟情"]
    assert await rooms.plugin.service.points(USER) == 0
    assert await rooms.plugin.service.points(OTHER) == 1


async def test_one_card_per_open_scored_turn_and_continuation(rooms):
    opened = await rooms.send("/mg 成语接龙 AI对弈")
    assert opened.consumed and not opened.background
    assert len(rooms.ctx.sent_images) == 1 and not rooms.replies
    game = rooms.only_chengyu_session()
    rejected = await submit_idiom(rooms, "一见钟情", ai_word="清心寡欲")
    assert "结果卡已发送" not in rejected and len(rooms.ctx.sent_images) == 1
    for word, reply in [("一见钟情", "情投意合"), ("合情合理", "礼尚往来")]:
        count = len(rooms.ctx.sent_images)
        report = await rooms.send("/mg 接龙 " + word)
        assert word in report.background and len(rooms.ctx.sent_images) == count and not rooms.replies
        result = await submit_idiom(rooms, word, game.previous_word, ai_word=reply)
        assert "结果卡已发送" in result and "cancel" in result
        assert word not in result and reply not in result
        assert len(rooms.ctx.sent_images) == count + 1
    continued = await rooms.send("/mg 成语接龙 继续")
    assert continued.consumed and not continued.background
    assert len(rooms.ctx.sent_images) == 4 and not rooms.replies
    assert "礼尚往来" in rooms.screenshots.calls[-1]
