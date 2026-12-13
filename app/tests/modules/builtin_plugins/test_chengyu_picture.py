"""成语接龙图片使用本局数据和仓库内的离线素材。"""

from __future__ import annotations

from unittest.mock import AsyncMock

from bs4 import BeautifulSoup
import pytest

from neobot_app.builtin_plugins.minigame.games.chengyu import ChengyuCard
from neobot_app.builtin_plugins.minigame.parts.chengyu_picture import render_chengyu_html
from test_minigame_plugin import FakeScreenshots, build, open_chengyu_group, submit_idiom


def picture(**overrides):
    data = {
        "title": "成语接龙",
        "target": 6,
        "steps": 0,
        "max_steps": 15,
        "step_timeout_seconds": 90,
        "status": "开局",
        "round_number": 1,
        "step_score": 1,
        "previous_word": "",
        "words": [],
        "footer": "",
    }
    data.update(overrides)
    data["subtitle"] = (
        f"群友对弈 · 第 {data['round_number']} 轮 · 第 {data['steps']}/{data['target']} 条 · {data['status']}"
    )
    return BeautifulSoup(render_chengyu_html(ChengyuCard(**data)), "html.parser")


@pytest.mark.parametrize(("target", "steps"), [(1, 0), (6, 3), (10, 10), (100, 41)])
def test_progress_tracks_actual_target(target, steps):
    doc = picture(target=target, steps=steps)
    card = doc.select_one("main.card")
    progress = card.select_one("[role=progressbar]")
    assert progress["aria-valuemax"] == str(target)
    assert progress["aria-valuenow"] == str(steps)
    assert f"第 {steps}/{target} 条" in card.get_text()
    if target <= 10:
        assert len(progress.select(".node")) == target
        assert len(progress.select(".done")) == steps
    assert "data:image/webp;base64," in doc.style.get_text()
    assert "url(" not in doc.style.get_text().replace("url(data:", "")


def test_second_round_carries_tail_and_uses_round_scoring():
    doc = picture(round_number=2, previous_word="画龙点睛", target=9, step_score=2)
    assert doc.select_one(".chengyu-word").get_text(strip=True) == "画龙点睛"
    assert doc.select_one(".chengyu-seal").get_text(strip=True) == "睛"
    for expected in ("第 2 轮", "每条 +2 分", "额外 +9 分", "90 秒", "15 步"):
        assert expected in doc.get_text()


def test_completed_card_escapes_word_history():
    submitted = "<img src=x onerror=alert(1)>"
    doc = picture(status="接龙中", steps=2, words=[submitted, "一见钟情"])
    assert submitted in doc.select_one(".history").get_text()
    assert not doc.select("img[src=x]")
    assert doc.select_one(".chengyu-seal").get_text(strip=True) == "情"
    assert "一见钟情" in doc.select_one(".history").get_text()


async def test_failed_image_receipt_preserves_open_submit_and_stop_text(tmp_path, monkeypatch):
    harness = await build(tmp_path, screenshots=FakeScreenshots())
    monkeypatch.setattr(harness.ctx, "send_image", AsyncMock(return_value={"status": "failed"}))
    try:
        opening = await open_chengyu_group(harness)
        assert opening.consumed and not opening.background
        assert len(harness.replies) == 3 and "小明" in harness.replies[-1]
        assert "本轮词录" not in harness.replies[-1]
        accepted = await submit_idiom(harness, "一技之长")
        assert accepted.count("一技之长") == 1 and "+1" in accepted
        assert "本轮词录" not in accepted and "结果卡已发送" not in accepted
        await harness.send("/mg stop")
        assert len(harness.replies) == 4 and "结束" in harness.replies[-1]
        assert "本轮词录" not in harness.replies[-1]
        assert await harness.plugin.service.count_records() == 1
    finally:
        await harness.close()
