"""历史总结（history compaction）的持久化、触发切分与长度约束。

覆盖 pure 部分：``runtime/history_summary.py`` 的存储、触发/60-40 切分、
总结长度上限与失败回退（不抛异常、返回 None）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from neobot_app.runtime.history_summary import (
    DEFAULT_COMPACTION_RATIO,
    DEFAULT_COMPACTION_THRESHOLD,
    HistorySummary,
    HistorySummaryStore,
    build_record,
    max_message_id,
    merge_covered_keys,
    plan_history_compaction,
    safe_queue_stem,
    summarize_history,
    truncate_to_budget,
)


class _Provider:
    """记录请求、返回预设内容的 provider 替身。"""

    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    async def chat(self, messages):
        self.calls.append(messages)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return reply


# ── 触发与切分 ──────────────────────────────────────────────────────


def test_below_threshold_does_not_trigger() -> None:
    plan = plan_history_compaction(total=DEFAULT_COMPACTION_THRESHOLD)
    assert plan.triggered is False
    assert plan.compress_count == 0


def test_above_threshold_compacts_sixty_percent() -> None:
    plan = plan_history_compaction(total=1000)
    assert plan.triggered is True
    assert plan.compress_count == 600
    assert plan.total - plan.compress_count == 400


def test_threshold_boundary_uses_configured_value() -> None:
    assert plan_history_compaction(total=10, threshold=10).triggered is False
    plan = plan_history_compaction(total=11, threshold=10)
    assert plan.triggered is True
    # 11 * 0.6 = 6.6 → 取整 6（剩下的 5 条照常渲染）
    assert plan.compress_count == 6


def test_ratio_rounding_ignores_float_noise() -> None:
    # 0.6 * 35 = 20.999999999999996，不能因为浮点误差退化成 20
    assert plan_history_compaction(total=35, threshold=1).compress_count == 21


def test_eviction_triggers_even_below_threshold() -> None:
    """队列窗口（默认 200）比阈值（默认 500）小，淘汰本身就说明超限。"""
    plan = plan_history_compaction(total=20, threshold=500, eviction_pending=True)
    assert plan.triggered is True
    assert plan.compress_count == 12


def test_custom_ratio() -> None:
    plan = plan_history_compaction(total=100, threshold=10, ratio=0.5)
    assert plan.compress_count == 50


def test_invalid_ratio_falls_back_to_default() -> None:
    for bad in (0, -1, 2.0, "0.6", None, True):
        plan = plan_history_compaction(total=100, threshold=10, ratio=bad)
        assert plan.compress_count == int(100 * DEFAULT_COMPACTION_RATIO)


def test_empty_backlog_never_triggers() -> None:
    plan = plan_history_compaction(total=0, eviction_pending=True)
    assert plan.triggered is False
    assert plan.compress_count == 0


def test_trigger_always_compacts_at_least_one() -> None:
    plan = plan_history_compaction(total=1, eviction_pending=True)
    assert plan.triggered is True
    assert plan.compress_count == 1


# ── 截断与长度上限 ──────────────────────────────────────────────────


def test_truncate_keeps_short_text() -> None:
    assert truncate_to_budget("abc", 10) == "abc"


def test_truncate_never_exceeds_budget() -> None:
    text = "x" * 500
    for budget in (1, 2, 10, 100, 499):
        truncated = truncate_to_budget(text, budget)
        assert len(truncated) <= budget


@pytest.mark.asyncio
async def test_summary_is_capped_at_target_chars() -> None:
    provider = _Provider(
        {"role": "assistant", "content": "长" * 30000},
        {"role": "assistant", "content": "还是长" * 30000},
    )
    summary = await summarize_history(
        provider, transcript="user: 你好\nassistant: 在的", target_chars=10000
    )
    assert summary is not None
    assert len(summary) <= 10000
    # 超长会先重试一次（把上次长度告诉模型），仍超长才硬截断
    assert len(provider.calls) == 2


@pytest.mark.asyncio
async def test_summary_accepts_within_budget_first_try() -> None:
    content = "## Participants\n- 小明\n## Open Threads\n- (none)"
    provider = _Provider({"role": "assistant", "content": content})
    summary = await summarize_history(
        provider, transcript="user: 在吗", target_chars=10000
    )
    assert summary == content
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_previous_summary_is_fed_into_the_request() -> None:
    provider = _Provider({"role": "assistant", "content": "## Participants\n- 小明"})
    await summarize_history(
        provider,
        transcript="user: 还记得上次说的吗",
        previous_summary="旧的总结内容-回锅肉",
        target_chars=10000,
    )
    prompt = provider.calls[0][-1]["content"]
    assert "旧的总结内容-回锅肉" in prompt
    assert "user: 还记得上次说的吗" in prompt
    assert "10000" in prompt


@pytest.mark.asyncio
async def test_summary_strips_code_fence() -> None:
    fence = chr(96) * 3
    provider = _Provider(
        {"role": "assistant", "content": f"{fence}markdown\n## Participants\n- 小明\n{fence}"}
    )
    summary = await summarize_history(provider, transcript="user: hi")
    assert summary is not None
    assert summary.startswith("## Participants")
    assert fence not in summary


@pytest.mark.asyncio
async def test_summary_returns_none_on_provider_error() -> None:
    provider = _Provider(RuntimeError("boom"))
    assert await summarize_history(provider, transcript="user: hi") is None


@pytest.mark.asyncio
async def test_summary_returns_none_on_empty_or_malformed_response() -> None:
    for reply in (
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "太短"},
        {"role": "assistant", "content": None},
        "not a dict",
        None,
    ):
        provider = _Provider(reply)
        assert await summarize_history(provider, transcript="user: hi") is None


@pytest.mark.asyncio
async def test_summary_returns_none_without_provider() -> None:
    assert await summarize_history(None, transcript="user: hi") is None
    assert await summarize_history(SimpleNamespace(), transcript="user: hi") is None


@pytest.mark.asyncio
async def test_summary_skips_empty_transcript() -> None:
    provider = _Provider({"role": "assistant", "content": "## Participants\n- x"})
    assert await summarize_history(provider, transcript="   ") is None
    assert provider.calls == []


# ── 存储 ────────────────────────────────────────────────────────────


def test_store_roundtrip(tmp_path) -> None:
    store = HistorySummaryStore(tmp_path)
    record = build_record(
        queue_key="42",
        summary="## Participants\n- 小明",
        covered_keys=("message:1", "message:2"),
        max_covered_message_id=2,
        covered_count=2,
    )
    assert store.save(record) is True

    loaded = store.load("42")
    assert loaded is not None
    assert loaded.summary == record.summary
    assert loaded.covered_keys == ("message:1", "message:2")
    assert loaded.max_covered_message_id == 2
    assert loaded.covered_count == 2
    assert loaded.updated_at == record.updated_at
    assert loaded.covers("message:1")
    assert not loaded.covers("message:3")
    # 原子写不留临时文件
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_store_returns_none_for_missing_key(tmp_path) -> None:
    assert HistorySummaryStore(tmp_path).load("nope") is None


def test_store_tolerates_corrupt_file(tmp_path) -> None:
    store = HistorySummaryStore(tmp_path)
    path = store.path_for("42")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert store.load("42") is None

    path.write_text(json.dumps({"summary": ""}), encoding="utf-8")
    assert store.load("42") is None

    path.write_text(json.dumps({"summary": "  ok  ", "covered_keys": "bad"}), encoding="utf-8")
    loaded = store.load("42")
    assert loaded is not None
    assert loaded.summary == "ok"
    assert loaded.covered_keys == ()


def test_store_key_is_filename_safe(tmp_path) -> None:
    store = HistorySummaryStore(tmp_path)
    tricky = "../../etc/passwd"
    stem = safe_queue_stem(tricky)
    assert "/" not in stem and "\\" not in stem and ".." not in stem
    path = store.path_for(tricky)
    assert path.parent == tmp_path
    # 不同 key 不撞名
    assert safe_queue_stem("42") != safe_queue_stem("43")
    assert safe_queue_stem("42") == safe_queue_stem("42")
    assert store.save(
        build_record(
            queue_key=tricky,
            summary="## Participants\n- x",
            covered_keys=(),
            max_covered_message_id=None,
            covered_count=0,
        )
    )
    loaded = store.load(tricky)
    assert loaded is not None
    assert loaded.queue_key == tricky


def test_store_refuses_empty_summary(tmp_path) -> None:
    store = HistorySummaryStore(tmp_path)
    record = HistorySummary(queue_key="42", summary="   ")
    assert store.save(record) is False
    assert store.load("42") is None


def test_default_root_follows_data_dir(monkeypatch, tmp_path) -> None:
    """不注入 root 时落在 <DATA_DIR>/chat_history，且跟着 NEOBOT_DATA_DIR 走。"""
    monkeypatch.setenv("NEOBOT_DATA_DIR", str(tmp_path / "data"))
    store = HistorySummaryStore()

    assert store.root == tmp_path / "data" / "chat_history"
    assert store.save(
        build_record(
            queue_key="42",
            summary="## Participants\n- 小明",
            covered_keys=("message:1",),
            max_covered_message_id=1,
            covered_count=1,
        )
    )
    assert (tmp_path / "data" / "chat_history").is_dir()
    assert store.load("42") is not None


# ── 覆盖集合与水位 ──────────────────────────────────────────────────


def test_merge_covered_keys_keeps_order_and_dedupes() -> None:
    merged = merge_covered_keys(["a", "b"], ["b", "c"])
    assert merged == ("a", "b", "c")


def test_merge_covered_keys_is_bounded() -> None:
    existing = [f"message:{index}" for index in range(5000)]
    merged = merge_covered_keys(existing, ["message:newest"])
    assert len(merged) <= 4000
    assert merged[-1] == "message:newest"
    assert merged[0] == "message:1001"


def test_max_message_id_reads_entry_messages() -> None:
    entries = [
        SimpleNamespace(message=SimpleNamespace(message_id=5)),
        SimpleNamespace(message=None),
        SimpleNamespace(message=SimpleNamespace(message_id=9)),
        SimpleNamespace(poke=object()),
    ]
    assert max_message_id(entries) == 9
    assert max_message_id([]) is None
