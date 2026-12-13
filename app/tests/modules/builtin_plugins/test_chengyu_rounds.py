"""成语接龙多轮进度、跨轮判重、并发和计分事务。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from neobot_app.builtin_plugins.minigame.config import MinigameConfig
from test_minigame_plugin import USER, build


@pytest.fixture
async def board(tmp_path, monkeypatch):
    config = MinigameConfig(chengyu_target_min=1, chengyu_target_max=1)
    harness = await build(tmp_path, config=config)
    game = harness.plugin.game_by_id("chengyu")
    request = harness.plugin.command_request(None, user_id=USER, user_name="小明", kind="group", conversation_id="888")
    monkeypatch.setattr(game, "deliver_card", AsyncMock(wraps=game.deliver_card))
    try:
        yield harness, game, request
    finally:
        await harness.close()


async def playing(game, request):
    await game.run(request)
    await game.run(replace(request, raw_args="加入", user_id=123))
    await game.run(replace(request, raw_args="开始"))
    return game.active_session(request)


async def test_missing_session_id_cannot_score_an_opening_word(board):
    _, game, request = board
    session = await playing(game, request)
    result = await game.submit(request, "一见钟情")
    assert "/mg 成语接龙 <成语>" in result
    assert session.steps == 0 and await request.service.count_records() == 0


async def test_keyword_judgment_uses_active_chat_only(board):
    harness, game, request = board
    session = await playing(game, request)
    event = {"raw_message": "接龙：一见钟情", "user_id": USER, "group_id": 888}
    assert session.judgment_context in harness.plugin.on_keyword(None, event)
    assert session.session_id not in harness.plugin.on_keyword(None, dict(event, group_id=999))
    harness.mono.advance(61)
    assert session.session_id not in harness.plugin.on_keyword(None, event)


@pytest.mark.parametrize("end", ["stop", "timeout"])
@pytest.mark.parametrize("previous_word", ["", "一见钟情"])
async def test_delayed_judgment_cannot_score_in_replacement_game(board, end, previous_word):
    harness, game, request = board
    old = await playing(game, request)
    old.target = 3
    if previous_word:
        await game.submit(request, previous_word, session_id=old.session_id)
    if end == "stop":
        await game.stop(request)
    else:
        harness.mono.advance(61)
    await playing(game, request)
    replacement = game.active_session(request)
    replacement.target = 3
    if previous_word:
        await game.submit(request, previous_word, session_id=replacement.session_id)
    words = list(replacement.words)
    records = await request.service.count_records()
    last_submit_at = replacement.last_submit_at
    harness.mono.advance(5)
    result = await game.submit(
        request,
        "情投意合",
        session_id=old.session_id,
        previous_word=previous_word,
        previous_tail="qing2",
        current_head="qing2",
    )
    assert "/mg 成语接龙 <成语>" in result
    assert replacement.words == words and replacement.last_submit_at == last_submit_at
    assert await request.service.count_records() == records


async def test_continue_preserves_chain_and_caps_step_score(board):
    harness, game, request = board
    continuation = replace(request, raw_args="继续")
    assert "没有进行中" in await game.run(continuation)
    await playing(game, request)
    assert "达成目标后" in await game.run(continuation)

    words = ["一见钟情", "情投意合", "合情合理", "礼尚往来"]
    readings = ["", "qing2", "he2", "li3"]
    session = harness.only_chengyu_session()
    for index, (word, reading) in enumerate(zip(words, readings, strict=True)):
        if index:
            await game.run(continuation)
            card = game.deliver_card.await_args.args[1]
            assert (card.steps, card.words, card.previous_word) == (0, [], words[index - 1])
            assert (card.round_number, card.step_score) == (index + 1, min(index + 1, 3))
            assert "用过" in await game.submit(request, words[0], session_id=session.session_id)
        result = await game.submit(
            replace(request, user_id=123) if index % 2 else request,
            word,
            session_id=session.session_id,
            previous_word=words[index - 1] if index else "",
            previous_tail=reading,
            current_head=reading,
        )
        assert f"本条 +{min(index + 1, 3)} 分" in result
        assert "额外 +1 分" in result and "/mg 成语接龙 继续" in result
        assert session.awaiting_continue
        assert "已达标" in await game.submit(request, "来日方长", session_id=session.session_id)
    assert session.words == words
    profile = await request.service.get_profile(USER)
    assert (profile["score"], profile["plays"], profile["wins"]) == (6, 2, 2)
    other = await request.service.get_profile(123)
    assert (other["score"], other["plays"], other["wins"]) == (7, 2, 2)
    rows = await harness.sql("SELECT score FROM mg_record ORDER BY id")
    assert [row["score"] for row in rows] == [1, 1, 2, 1, 3, 1, 3, 1]


async def test_stale_tail_and_simultaneous_submissions_only_score_once(board):
    _, game, request = board
    session = await playing(game, request)
    session.target = 2
    await game.submit(request, "一见钟情", session_id=session.session_id)
    for previous_word in (None, "另有其人"):
        result = await game.submit(
            request,
            "情投意合",
            session_id=session.session_id,
            previous_word=previous_word,
            previous_tail="qing2",
            current_head="qing2",
        )
        assert "实际上一条" in result

    kwargs = {
        "session_id": session.session_id,
        "previous_word": "一见钟情",
        "previous_tail": "qing2",
        "current_head": "qing2",
    }
    results = await asyncio.gather(
        game.submit(replace(request, user_id=123), "情投意合", **kwargs),
        game.submit(replace(request, user_id=123), "情同手足", **kwargs),
    )
    assert sum("达标额外 +2 分" in result for result in results) == 1
    assert session.steps == 2
    assert await request.service.points(USER) + await request.service.points(123) == 4
    assert await request.service.count_records() == 3


async def test_waiting_round_expires_without_affecting_another_chat(board):
    harness, game, request = board
    await playing(game, request)
    await game.submit(request, "一见钟情", session_id=game.active_session(request).session_id)
    harness.mono.advance(61)
    private = replace(request, kind="private")
    await game.run(private)
    assert "没有进行中" in await game.run(replace(request, raw_args="继续"))
    assert harness.plugin._closed_sessions[-1]["reason"] == "timeout"
    assert set(harness.plugin.chengyu_sessions) == {"private:888"}
    assert await request.service.points(USER) == 2


async def test_rejected_reading_leaves_step_clock_and_score_unchanged(board):
    harness, game, request = board
    session = await playing(game, request)
    session.target = 3
    await game.submit(request, "一见钟情", session_id=session.session_id)
    submitted_at = session.last_submit_at
    harness.mono.advance(30)
    result = await game.submit(
        replace(request, user_id=123),
        "清心寡欲",
        session_id=session.session_id,
        previous_word="一见钟情",
        previous_tail="qing2",
        current_head="qing2",
    )
    assert "已记录" not in result
    assert session.words == ["一见钟情"] and session.last_submit_at == submitted_at
    harness.mono.advance(31)
    assert "没有进行中" in await game.submit(request, "情投意合", session_id=session.session_id)
    assert await request.service.points(USER) == 1


async def test_failed_ledger_write_can_retry_the_same_submission(board):
    _, game, request = board
    session = await playing(game, request)
    service = request.service
    await service._run(
        "CREATE TRIGGER fail_chengyu BEFORE INSERT ON mg_record WHEN NEW.game_id = 'chengyu' "
        "BEGIN SELECT RAISE(ABORT, 'test rollback'); END"
    )
    with pytest.raises(IntegrityError, match="test rollback"):
        await game.submit(request, "一见钟情", session_id=session.session_id)
    assert session.steps == 0 and not session.awaiting_continue
    assert await service.points(USER) == 0 and await service.count_records() == 0
    await service._run("DROP TRIGGER fail_chengyu")
    assert "达标额外 +1 分" in await game.submit(request, "一见钟情", session_id=session.session_id)
    assert await service.points(USER) == 2 and await service.count_records() == 2
