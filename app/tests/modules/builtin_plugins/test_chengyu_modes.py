"""从实际命令和判词工具验证成语接龙的两种对手。"""

import asyncio

import pytest

from neobot_app.builtin_plugins.minigame.config import MinigameConfig
from test_minigame_plugin import OTHER, STRANGER, USER, FakeScreenshots, build, make_message, submit_idiom


@pytest.fixture
async def arena(tmp_path):
    config = MinigameConfig(chengyu_target_min=2, chengyu_target_max=2)
    harness = await build(tmp_path, config=config, screenshots=FakeScreenshots())
    try:
        yield harness
    finally:
        await harness.close()


async def test_ai_game_alternates_and_only_scores_the_human(arena):
    opening = await arena.send("/mg 成语接龙 AI对弈")
    assert not opening.background and "AI 对弈" in arena.screenshots.calls[-1]
    game = arena.only_chengyu_session()
    assert "发起者" in await submit_idiom(arena, "一见钟情", _requester_id=OTHER, ai_word="情投意合")
    for reply in ("", "一见钟情", "清心寡欲"):
        assert "已记录" not in await submit_idiom(arena, "一见钟情", ai_word=reply)
    assert game.steps == 0 and await arena.plugin.service.count_records() == 0
    first = await submit_idiom(arena, "一见钟情", ai_word="情投意合")
    assert "结果卡已发送" in first and "情投意合" in arena.screenshots.calls[-1] and game.steps == 1
    assert "用过" in await submit_idiom(arena, "情投意合", "情投意合", ai_word="合情合理")
    assert "结果卡已发送" in await submit_idiom(arena, "合情合理", "情投意合", ai_word="礼尚往来")
    assert "本轮达标" in arena.screenshots.calls[-1]
    assert game.words == ["一见钟情", "情投意合", "合情合理", "礼尚往来"]
    assert game.steps == 2 and await arena.plugin.service.points(USER) == 4
    await arena.send("/mg 成语接龙 继续")
    assert game.steps == 0 and game.previous_word == "礼尚往来"


async def test_group_game_rejects_bot_words_and_switching_mid_game(arena):
    await arena.send("/mg 成语接龙 群友对弈")
    assert "报名" in arena.replies[-1]
    session = arena.only_chengyu_session()
    await arena.send("/mg 成语接龙 开始")
    assert "至少两名" in arena.replies[-1]
    assert "已记录" not in await submit_idiom(arena, "一见钟情")
    message = make_message("/mg 成语接龙 加入", user_id=OTHER, name="账号昵称")
    message.sender.card = "阿青"
    await arena.service.handle_message(message, kind="group", queue_key="888")
    await arena.service.handle_message(message, kind="group", queue_key="888")
    assert "已报名" in arena.replies[-1]
    await arena.send("/mg 成语接龙 开始", user_id=OTHER)
    assert "只有发起者" in arena.replies[-1]
    third = make_message("/mg 成语接龙 加入", user_id=STRANGER, name="小林")
    third.sender.card = "  "
    await arena.service.handle_message(third, kind="group", queue_key="888")
    opening = await arena.send("/mg 成语接龙 开始")
    assert not opening.background and "轮到「小明」接龙" in arena.screenshots.calls[-1]
    await arena.send("/mg 成语接龙 加入", user_id=9999)
    assert "锁定" in arena.replies[-1]
    await arena.send("/mg 成语接龙 AI对弈")
    assert arena.only_chengyu_session() is session
    assert "已记录" not in await submit_idiom(arena, "一见钟情", ai_word="情投意合")
    scored = await submit_idiom(arena, "一见钟情")
    assert "结果卡已发送" in scored
    assert "轮到「阿青」接龙" in arena.screenshots.calls[-1]
    assert "已记录" not in await submit_idiom(arena, "情投意合", "一见钟情")
    assert "结果卡已发送" in await submit_idiom(arena, "情投意合", "一见钟情", _requester_id=OTHER)
    assert "本轮达标" in arena.screenshots.calls[-1]
    assert session.words == ["一见钟情", "情投意合"]
    assert await arena.plugin.service.points(USER) == 1
    assert await arena.plugin.service.points(OTHER) == 3

    await arena.send("/mg 成语接龙 继续")
    assert "轮到「小林」接龙" in await submit_idiom(arena, "合情合理", "情投意合")
    replies = await asyncio.gather(
        *(submit_idiom(arena, "合情合理", "情投意合", _requester_id=STRANGER) for _ in range(2))
    )
    assert sum("已记录" in reply for reply in replies) == 1
    assert "轮到「小明」接龙" in arena.screenshots.calls[-1]
    assert "已记录" in await submit_idiom(arena, "礼尚往来", "合情合理")


async def test_lobby_deadline_is_fixed_at_five_minutes(arena):
    await arena.send("/mg 成语接龙 群友对弈")
    arena.mono.advance(299)
    await arena.send("/mg 成语接龙 加入", user_id=OTHER)
    assert "报名成功" in arena.replies[-1]
    arena.mono.advance(1)
    await arena.send("/mg 成语接龙 开始")
    assert "过期" in arena.replies[-1]
    assert not arena.plugin.chengyu_sessions
    assert await arena.plugin.service.count_records() == 0


async def test_last_second_start_gives_the_first_player_a_full_turn(arena):
    await arena.send("/mg 成语接龙")
    arena.mono.advance(299)
    await arena.send("/mg 成语接龙 加入", user_id=OTHER)
    await arena.send("/mg 成语接龙 开始")
    arena.mono.advance(59)
    assert "已记录" not in await submit_idiom(arena, "一见钟情", _requester_id=STRANGER)
    assert "已记录" in await submit_idiom(arena, "一见钟情")
    arena.mono.advance(61)
    assert "没有进行中" in await submit_idiom(arena, "情投意合", "一见钟情", _requester_id=OTHER)
    assert await arena.plugin.service.points(USER) == 1


async def test_private_chat_defaults_to_ai_and_cannot_open_a_group_lobby(arena):
    await arena.send("/mg 成语接龙 群友对弈", kind="private")
    assert "群聊" in arena.replies[-1] and not arena.plugin.chengyu_sessions
    reply = await arena.send("/mg 成语接龙", kind="private")
    assert not reply.background and "AI 对弈" in arena.screenshots.calls[-1]
