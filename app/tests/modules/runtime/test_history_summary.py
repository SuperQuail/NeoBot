"""历史总结（history compaction）的纯逻辑：触发切分、长度约束、进程内存存储。

覆盖 ``runtime/history_summary.py`` 里与编排器无关的部分：

- 触发/切分：未覆盖消息总数 <= ``history_compaction_keep_messages``（默认 200）不触发；
  超过就压最早的 ``total - keep`` 条；
- 总结生成：≤ target_chars、超长重试一次再硬截断、旧总结进请求、失败返回 None、
  上游超时与一般失败分开标；
- 存储：**只在进程内存**（重启/新建实例即丢），不碰文件系统；
- 不设本地截止时间：模块里没有 ``asyncio.wait_for``。
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from neobot_app.runtime import history_summary
from neobot_app.runtime.compact import compact_messages
from neobot_app.runtime.history_summary import (
    DEFAULT_COMPACTION_KEEP_MESSAGES,
    MAX_COVERED_KEYS,
    SUMMARY_STATUS_FAILED,
    SUMMARY_STATUS_OK,
    SUMMARY_STATUS_TIMEOUT,
    HistorySummary,
    HistorySummaryStore,
    build_record,
    is_upstream_timeout,
    max_message_id,
    merge_covered_keys,
    normalize_keep_messages,
    plan_history_compaction,
    summarize_history,
    summarize_history_attempt,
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


class _UpstreamTimeout(Exception):
    """模拟 provider SDK 自己的超时异常（类名带 Timeout）。"""


# ── 触发与切分 ──────────────────────────────────────────────────────


def test_exactly_keep_messages_does_not_trigger() -> None:
    """消息总数正好等于保留条数（默认 200）→ 不压缩。"""
    plan = plan_history_compaction(total=DEFAULT_COMPACTION_KEEP_MESSAGES)
    assert plan.triggered is False
    assert plan.compress_count == 0
    assert plan.keep_recent == DEFAULT_COMPACTION_KEEP_MESSAGES


def test_below_keep_messages_does_not_trigger() -> None:
    for total in (0, 1, 50, 199):
        assert plan_history_compaction(total=total).triggered is False


def test_over_keep_compacts_only_the_excess() -> None:
    """总数 250、保留 200 → 只压最早的 50 条，最新 200 条原样留着。"""
    plan = plan_history_compaction(total=250)
    assert plan.triggered is True
    assert plan.compress_count == 50
    assert plan.total - plan.compress_count == DEFAULT_COMPACTION_KEEP_MESSAGES


def test_trigger_boundary_is_one_over_keep() -> None:
    plan = plan_history_compaction(total=201)
    assert plan.triggered is True
    assert plan.compress_count == 1


def test_custom_keep_messages() -> None:
    plan = plan_history_compaction(total=100, keep_recent=10)
    assert plan.triggered is True
    assert plan.compress_count == 90
    assert plan.keep_recent == 10


def test_invalid_keep_messages_falls_back_to_default() -> None:
    for bad in (0, -1, "200", None, True, 200.0):
        assert normalize_keep_messages(bad) == DEFAULT_COMPACTION_KEEP_MESSAGES
        plan = plan_history_compaction(total=201, keep_recent=bad)
        assert plan.compress_count == 1


def test_zero_total_never_triggers() -> None:
    assert plan_history_compaction(total=0, keep_recent=0).triggered is False


# ── 截断与长度上限 ──────────────────────────────────────────────────


def test_truncate_keeps_short_text() -> None:
    assert truncate_to_budget("abc", 10) == "abc"


def test_truncate_never_exceeds_budget() -> None:
    text = "x" * 500
    for budget in (1, 2, 10, 100, 499):
        assert len(truncate_to_budget(text, budget)) <= budget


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
    summary = await summarize_history(provider, transcript="user: 在吗", target_chars=10000)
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


# ── 状态分类：只有上游超时才标 timeout ──────────────────────────────


@pytest.mark.asyncio
async def test_upstream_timeout_is_reported_as_timeout() -> None:
    provider = _Provider(_UpstreamTimeout("read timed out"))
    outcome = await summarize_history_attempt(provider, transcript="user: hi")
    assert outcome.summary is None
    assert outcome.status == SUMMARY_STATUS_TIMEOUT
    assert outcome.timed_out is True


@pytest.mark.asyncio
async def test_builtin_timeout_error_is_reported_as_timeout() -> None:
    provider = _Provider(TimeoutError("upstream timed out"))
    outcome = await summarize_history_attempt(provider, transcript="user: hi")
    assert outcome.status == SUMMARY_STATUS_TIMEOUT


@pytest.mark.asyncio
async def test_generic_failure_is_not_a_timeout() -> None:
    provider = _Provider(RuntimeError("boom"))
    outcome = await summarize_history_attempt(provider, transcript="user: hi")
    assert outcome.summary is None
    assert outcome.status == SUMMARY_STATUS_FAILED
    assert outcome.timed_out is False


@pytest.mark.asyncio
async def test_success_outcome_is_ok() -> None:
    provider = _Provider({"role": "assistant", "content": "## Participants\n- 小明"})
    outcome = await summarize_history_attempt(provider, transcript="user: hi")
    assert outcome.ok is True
    assert outcome.status == SUMMARY_STATUS_OK


def test_is_upstream_timeout_matches_sdk_style_exceptions() -> None:
    assert is_upstream_timeout(TimeoutError("x")) is True
    assert is_upstream_timeout(_UpstreamTimeout("x")) is True
    assert is_upstream_timeout(RuntimeError("x")) is False
    assert is_upstream_timeout(None) is False


def _calls_and_keywords(path: str) -> tuple[set[str], set[str]]:
    """模块里实际调用到的函数名与关键字参数名（只看代码，不看注释/文档串）。"""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    calls: set[str] = set()
    keywords: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            calls.add(node.func.attr)
        elif isinstance(node.func, ast.Name):
            calls.add(node.func.id)
        keywords.update(kw.arg for kw in node.keywords if kw.arg)
    return calls, keywords


def test_history_summary_never_creates_a_local_deadline() -> None:
    """不设本地超时：压缩链路里没有 wait_for / asyncio.timeout，也不传 timeout=。"""
    calls, keywords = _calls_and_keywords(history_summary.__file__)
    assert "wait_for" not in calls
    assert "timeout" not in calls
    assert "timeout" not in keywords


def test_compact_module_has_no_local_deadline() -> None:
    from neobot_app.runtime import compact

    calls, keywords = _calls_and_keywords(compact.__file__)
    assert "wait_for" not in calls
    assert "timeout" not in calls
    assert "timeout" not in keywords


@pytest.mark.asyncio
async def test_compact_messages_takes_no_timeout_argument() -> None:
    """compact_messages 的签名里不再有 timeout（旧调用方会立刻报 TypeError）。"""
    assert "timeout" not in inspect.signature(compact_messages).parameters


# ── 存储（纯内存，重启即丢） ────────────────────────────────────────


def test_store_roundtrip_in_memory() -> None:
    store = HistorySummaryStore()
    record = build_record(
        queue_key="42",
        summary="## Participants\n- 小明",
        covered_keys=("message:1", "message:2"),
        max_covered_message_id=2,
        covered_count=2,
    )
    assert store.save(record) is True
    assert "42" in store.keys()

    loaded = store.load("42")
    assert loaded is not None
    assert loaded.summary == record.summary
    assert loaded.covered_keys == ("message:1", "message:2")
    assert loaded.max_covered_message_id == 2
    assert loaded.covered_count == 2
    assert loaded.updated_at == record.updated_at
    assert loaded.covers("message:1")
    assert not loaded.covers("message:3")


def test_store_returns_none_for_missing_key() -> None:
    assert HistorySummaryStore().load("nope") is None
    assert HistorySummaryStore().load("") is None


def test_new_store_instance_loses_the_summary() -> None:
    """重启（新建 store / 新建编排器实例）后总结自然丢失。"""
    store = HistorySummaryStore()
    store.save(
        build_record(
            queue_key="42",
            summary="## Participants\n- 小明",
            covered_keys=("message:1",),
            max_covered_message_id=1,
            covered_count=1,
        )
    )
    assert store.load("42") is not None
    # 进程重启 = 新的 store 实例：什么都没有了
    assert HistorySummaryStore().load("42") is None


def test_store_refuses_empty_summary() -> None:
    store = HistorySummaryStore()
    assert store.save(HistorySummary(queue_key="42", summary="   ")) is False
    assert store.load("42") is None
    assert store.save(HistorySummary(queue_key="", summary="## ok")) is False


def test_store_overwrites_previous_summary_for_the_same_key() -> None:
    store = HistorySummaryStore()
    store.save(
        build_record(
            queue_key="42",
            summary="第一份总结",
            covered_keys=("message:1",),
            max_covered_message_id=1,
            covered_count=1,
        )
    )
    store.save(
        build_record(
            queue_key="42",
            summary="第二份总结",
            covered_keys=("message:1", "message:2"),
            max_covered_message_id=2,
            covered_count=2,
        )
    )
    loaded = store.load("42")
    assert loaded is not None
    assert loaded.summary == "第二份总结"
    assert loaded.covered_count == 2


def test_store_delete_and_clear() -> None:
    store = HistorySummaryStore()
    for key in ("42", "43"):
        store.save(
            build_record(
                queue_key=key,
                summary="## Participants\n- 小明",
                covered_keys=(),
                max_covered_message_id=None,
                covered_count=0,
            )
        )
    assert store.delete("42") is True
    assert store.delete("42") is False
    assert store.load("42") is None
    assert store.load("43") is not None
    store.clear()
    assert store.load("43") is None


def test_store_writes_nothing_to_disk(monkeypatch, tmp_path) -> None:
    """总结不落盘：既不会碰 DATA_DIR，也不会凭空造出任何文件。"""
    monkeypatch.setenv("NEOBOT_DATA_DIR", str(tmp_path / "data"))
    store = HistorySummaryStore()
    store.save(
        build_record(
            queue_key="../../etc/passwd",
            summary="## Participants\n- 小明",
            covered_keys=("message:1",),
            max_covered_message_id=1,
            covered_count=1,
        )
    )
    assert store.load("../../etc/passwd") is not None
    assert list(tmp_path.rglob("*")) == []


# ── 覆盖集合与水位 ──────────────────────────────────────────────────


def test_merge_covered_keys_keeps_order_and_dedupes() -> None:
    merged = merge_covered_keys(["a", "b"], ["b", "c"])
    assert merged == ("a", "b", "c")


def test_merge_covered_keys_is_bounded() -> None:
    existing = [f"message:{index}" for index in range(5000)]
    merged = merge_covered_keys(existing, ["message:newest"])
    assert len(merged) == MAX_COVERED_KEYS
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


# ── 工具调用与思考：规则要求折进总结 ────────────────────────────────


def test_summary_rules_require_folding_tool_calls_and_reasoning() -> None:
    """rolling 规则要把 transcript 里的工具调用行（参数/结果/思考）折进总结。

    压完就不再渲染，总结是那批消息唯一的活口：规则里必须点名工具调用行的形态与
    「必须折进来」，否则模型会把它们当噪声丢掉。
    """
    rules = history_summary.HISTORY_SUMMARY_RULES
    assert "[工具调用]" in rules
    assert "参数" in rules and "结果" in rules and "思考" in rules
    assert "{target_chars}" in rules  # 预算占位符仍在（由 summarize_history_attempt 填充）


@pytest.mark.asyncio
async def test_summary_request_carries_tool_call_transcript() -> None:
    """工具调用 transcript 原样进压缩请求，且规则段落同时在场。"""
    provider = _Provider({"role": "assistant", "content": "## Key Technical Concepts\n- 查了天气"})
    transcript = (
        "[工具调用] web_search 成功 · 参数={\"query\": \"天气\"} · "
        "结果={\"ok\": true} · 思考=先查天气再决定"
    )
    await summarize_history(provider, transcript=transcript, target_chars=4000)

    prompt = provider.calls[0][-1]["content"]
    assert transcript in prompt
    assert "[工具调用]" in prompt
    assert "4000" in prompt
