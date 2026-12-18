"""端到端管线层缓存命中率仿真：假消息队列 + 假 provider + 真实 ReplyOrchestrator。

量什么
------
把这个仓库**真实**的回复管线跑起来——提示词装配 → Agno session 历史回放 → provider
请求——逐轮记录真正发给模型的请求（工具定义 + system + 消息序列），对相邻两次请求
算最长公共前缀（LCP）：``hit_i = LCP / len(prompt_i)``。

为什么值得这样盯着
------------------
前缀缓存只在「本轮请求是上一轮请求的纯延长」时才命中。管线里有四处会破坏它：

* **system 提示词**在位置 0——它变一个字节，后面全部失效；
* **Agno 会话回放窗口**默认上限 500 条，超限后 ``get_messages(limit=N)`` 取「最后 N 条」，
  窗口头每轮滑掉几条 → 前缀每轮全灭（现在由 ``trim_history`` 一次性裁到 70% 打断滑窗）；
* **历史总结检查点** ``<compacted-summary>`` 的排位——排在聊天记录之前会让整段历史陪跑失效；
* **技能激活清单**跨管线丢失——重建后 tools 数组退回基础集，请求里的 tools 段跟着变。

所以这里断言的是「稳态每轮命中率高位」，而不是某个函数的返回值；并且额外断言更强的那条
不变量：**上一轮请求整体就是本轮请求的前缀**（纯追加）。

本文件只放用例；仿真设施在 ``cache_pipeline_sim_support.py``（替身 / 工厂 / 门槛常量），
观测与事件驱动在 ``cache_pipeline_sim_harness.py``（请求记录、LCP 命中率、``_simulate``）。
两个模块都不以 ``test_`` 开头，不会被 pytest 收集。

一条旁证（已修复，见 fix(29)）
------------------------------
重建点上，队列渲染出来的自身发言历史（tool 结果文本是「你通过 send_reply（群 X）发送了：…」
这样的注记）与 Agno 会话里存的那条工具结果（``{"ok": true, "sent_count": …, "parts": …}``）
正文不同。修复前 ``known_prefix`` 会从第一条自身发言起失配 → 之后的窗口会被再发一次
（不打断前缀缓存但请求逐轮变胖，10 个事件从 9.2K 涨到 41.6K 字符，还会把重复的
tool_call_id 写进会话触发上游 400）；现在工具消息/带 tool_calls 的 assistant 按
调用 id 对齐指纹，不再受正文渲染差异影响。
"""

from __future__ import annotations

import json
import statistics
from types import SimpleNamespace
from typing import Sequence

import pytest
from neobot_app.reply.orchestrator import ReplyOrchestrator
from neobot_app.runtime.compact import COMPACT_MARKER_OPEN

from .cache_pipeline_sim_harness import (
    _SimProvider,
    _hits,
    _lcp_length,
    _print_rounds,
    _serialize_message,
    _simulate,
)
from .cache_pipeline_sim_support import (
    INJECTED_BLOCK_HIT_FLOOR,
    QUEUE_KEY,
    STEADY_HIT_FLOOR,
    WARMUP_MESSAGES,
    _FakeSkillManager,
    _group_message,
    _make_orchestrator,
    _make_queue,
    _speaker_id,
)


@pytest.fixture(autouse=True)
def _clean_skill_activation_registry():
    """按需加载技能的跨管线记忆是模块级全局表，逐用例隔离，别漏给别的用例。"""
    from neobot_app.reply.orchestrator_parts.skill_activation_state import clear_all

    clear_all()
    yield
    clear_all()


# ── 场景 a：常规多轮（同一会话、多事件、每事件 1~2 次模型调用）──────


async def test_steady_state_multi_turn_keeps_prefix_hit_rate_high(monkeypatch):
    """同一会话连续 10 个事件：除冷启动外每轮都是纯追加，命中率稳居高位。"""
    events = 10
    provider, rounds, _trims, _starts = await _simulate(
        monkeypatch, events=events, warmup=WARMUP_MESSAGES
    )

    _print_rounds("常规多轮", rounds)
    assert len(provider.requests) >= events, "每个事件至少一次模型调用"
    assert rounds, "至少要有两轮请求才能谈命中率"

    broken = [item for item in rounds if not item["pure_append"]]
    assert not broken, (
        "稳态下每次请求都应当是上一轮请求的纯延长，实际断裂在: "
        f"{[(item['round'], round(item['hit'], 3)) for item in broken]}"
    )
    hits = _hits(rounds)
    assert min(hits) >= STEADY_HIT_FLOOR, f"稳态前缀命中率过低: {[round(h, 3) for h in hits]}"
    assert statistics.mean(hits) >= 0.90, f"平均前缀命中率过低: {statistics.mean(hits):.3f}"
    # 单轮新增远小于整条请求：没有「整段历史被当成新消息重发」的翻倍式膨胀
    lengths = [item["length"] for item in rounds]
    growth = [lengths[index] - lengths[index - 1] for index in range(1, len(lengths))]
    assert max(growth) < lengths[-1] / 2, (
        f"出现整段历史重发式膨胀: growth={growth} lengths={lengths}"
    )


# ── 场景 b：会话被推过 Agno 回放上限，靠 trim_history 打断滑窗 ──────


async def test_replay_cap_trim_keeps_steady_state_hit_rate_high(monkeypatch):
    """把回放上限压到 40 条：撞线后不会每轮滑窗掉命中，裁剪只让当轮失效。"""
    cap = 40
    provider, rounds, trims, _starts = await _simulate(
        monkeypatch, events=16, warmup=WARMUP_MESSAGES, history_cap=cap
    )

    _print_rounds("回放上限 40", rounds)
    assert len(trims) >= 2, f"会话没有撞到回放上限（裁剪 {len(trims)} 次），用例失去意义"
    assert all(removed > 0 for removed in trims.values())

    broken = {item["round"] for item in rounds if not item["pure_append"]}
    assert broken, "用例前提：撞线一定带来若干轮掉命中（滑窗 / 裁剪当轮）"

    # 1) 裁剪只影响当轮：裁剪之后的下一轮立刻回到纯追加
    for trim_index in trims:
        following = next(
            (item for item in rounds if item["round"] == trim_index + 1), None
        )
        assert following is not None, f"裁剪（第 {trim_index} 次请求前）之后没有下一轮可比"
        assert following["pure_append"], (
            f"裁剪后的第 {following['round']} 轮没有回到纯追加 "
            f"(hit={following['hit']:.3f})——窗口还在滑"
        )
        assert following["hit"] >= STEADY_HIT_FLOOR

    # 2) 掉命中是局部的：每一轮断裂都紧挨着一次裁剪，不是持续滑窗
    total_rounds = len(rounds)
    for index in sorted(broken):
        nearby_trim = any(index <= trim <= index + 2 for trim in trims)
        # 用例在两次裁剪之间收尾时，最后两轮没有「下一次裁剪」可归因，放过
        trailing = index > total_rounds - 2
        assert nearby_trim or trailing, (
            f"第 {index} 轮掉命中却不在任何一次裁剪附近（裁剪点: {sorted(trims)}）"
            "——说明窗口在逐轮滑动"
        )

    # 3) 连续掉命中的轮次是有限的（旧行为下会一路掉到底）
    longest = 0
    run = 0
    for item in rounds:
        run = 0 if item["pure_append"] else run + 1
        longest = max(longest, run)
    assert longest <= 3, f"出现连续 {longest} 轮掉命中——窗口没有被打断"

    # 4) 撞线之后的整体命中率仍然明显高于「只剩 system 前缀」的地板
    first_break = min(broken)
    after = [item for item in rounds if item["round"] >= first_break]
    pure = [item for item in after if item["pure_append"]]
    assert pure, "撞线之后应当还有纯追加轮次"
    # 中位数而不是均值：新事件那一轮会一次性追加较多内容，把均值往下拽
    assert statistics.median([item["hit"] for item in pure]) >= 0.90
    assert statistics.mean([item["hit"] for item in after]) >= 0.60, (
        f"撞线后整体命中率过低: {[round(item['hit'], 3) for item in after]}"
    )


async def test_without_trim_the_replay_window_slides_every_round(monkeypatch):
    """反证（旧行为）：不裁剪时，撞线之后每一轮回放窗口都在滑，命中率跌到地板。

    这条用例描述的是 ``trim_history`` 出现**之前**的行为：Agno 的
    ``get_messages(limit=N)`` 只取最后 N 条，会话超过上限后窗口头每轮滑掉几条，
    请求前缀每轮全灭。留着它是为了让「已修复」这件事可被度量。
    """
    from neobot_app.reply.agno_adapter.session import AgnoSessionStore

    cap = 40

    async def _no_trim(self, session_id, *, max_messages=None):
        return 0

    monkeypatch.setattr(AgnoSessionStore, "trim_history", _no_trim)
    provider, rounds, _trims, _starts = await _simulate(
        monkeypatch, events=16, warmup=WARMUP_MESSAGES, history_cap=cap
    )

    _print_rounds("不裁剪（旧行为）", rounds)
    broken = [item for item in rounds if not item["pure_append"]]
    assert broken, "会话没有撞到回放上限，反证失去意义"

    first_break = min(item["round"] for item in broken)
    after = [item for item in rounds if item["round"] >= first_break]
    pure_after = [item for item in after if item["pure_append"]]
    # 旧行为：撞线之后几乎每轮都在滑（允许最后一两轮因为用例结束而没被观测到）
    assert len(pure_after) <= 2, (
        f"不裁剪竟然还有 {len(pure_after)}/{len(after)} 轮是纯追加——反证不成立"
    )
    assert statistics.mean([item["hit"] for item in after]) < 0.6, (
        "不裁剪时命中率应当跌到「只剩 system 前缀」的地板"
    )


# ── 场景 c：技能按需加载 + 管线重建后工具表一致 ────────────────────


async def test_skill_activation_survives_pipeline_rebuild_with_same_tools(monkeypatch):
    """模型按需加载技能后重建管线：激活清单恢复，tools 段逐字节不变。"""
    # 第 1 次模型调用先加载技能（此时 tools 里只有常驻集）
    provider = _SimProvider(load_skills_at={0})
    provider, rounds, _trims, starts = await _simulate(
        monkeypatch,
        events=4,
        warmup=WARMUP_MESSAGES,
        provider=provider,
        skill_manager=_FakeSkillManager(),
    )

    _print_rounds("技能按需加载", rounds)
    tool_arrays = [
        json.dumps(request["tools"], ensure_ascii=False, sort_keys=True, default=str)
        for request in provider.requests
    ]

    # 加载前：只有常驻技能的工具（加 skills__load_tools 这个加载器）
    before = {tool["function"]["name"] for tool in provider.requests[0]["tools"]}
    assert "sim_base__ping" in before
    assert "sim_deferred__work" not in before
    assert "skills__load_tools" in before, "加载器本身必须常驻（enum 稳定）"

    # 加载之后：新工具立刻进 tools（同一管线内下一轮模型调用）
    loaded = {tool["function"]["name"] for tool in provider.requests[1]["tools"]}
    assert "sim_deferred__work" in loaded

    # 管线重建（第 2 个事件起）：恢复激活清单 → tools 段与重建前逐字节一致
    first_request_of_event2 = starts[1]
    rebuilt_tools = tool_arrays[first_request_of_event2]
    assert rebuilt_tools == tool_arrays[first_request_of_event2 - 1], (
        "管线重建后 tools 段变化会打掉整个请求的前缀（它排在 messages 之前）"
    )

    # 载入技能的那一轮可以掉命中（tools 变了），重建之后必须全是纯追加
    after_rebuild = [item for item in rounds if item["round"] > first_request_of_event2]
    assert [item["round"] for item in after_rebuild if not item["pure_append"]] == []
    assert min(_hits(after_rebuild)) >= STEADY_HIT_FLOOR

    # 加载当轮的命中必然塌：tools 段排在请求最前面，它一变，后面全对不上
    assert tool_arrays[0] != tool_arrays[1]
    assert not rounds[0]["pure_append"]
    assert rounds[0]["hit"] < STEADY_HIT_FLOOR, (
        f"tools 变化应当打断前缀，实际 hit={rounds[0]['hit']:.3f}"
    )


# ── 场景 d：历史总结检查点在聊天记录之后 ──────────────────────────

SUMMARY_A = "## 更早的对话\n- 大家聊了周末爬山（总结 A）"
SUMMARY_B = "## 更早的对话\n- 大家改聊了周末去看海（总结 B）"


def _seed_summary(orch: ReplyOrchestrator, text: str) -> None:
    """把一份历史总结写进内存存储（等价于后台压缩刚压完的产出）。"""
    from neobot_app.runtime.history_summary import build_record

    saved = orch._history_summary_store().save(
        build_record(
            queue_key=QUEUE_KEY,
            summary=text,
            covered_keys=[],
            max_covered_message_id=None,
            covered_count=0,
        )
    )
    assert saved, "总结写入失败"


def _fake_event():
    """一份刚创建的事件（PENDING，装填提示词时会自己转到 BUILDING_PROMPT）。"""
    from neobot_app.reply.event import ReplyEvent

    event = ReplyEvent()
    event.conversation_ref = SimpleNamespace(kind="group", id=QUEUE_KEY)
    return event


def _checkpoint_index(messages: Sequence[dict]) -> int:
    indexes = [
        index
        for index, message in enumerate(messages)
        if COMPACT_MARKER_OPEN in str(message.get("content", ""))
    ]
    assert len(indexes) == 1, f"应当恰好有一条总结检查点，实际 {len(indexes)} 条"
    return indexes[0]


async def test_summary_update_between_events_keeps_prefix_hit_rate_high(monkeypatch):
    """管线重建点首次读到新总结：历史前缀照旧，请求仍然是纯追加。"""
    events = 6
    provider = _SimProvider()

    def _seed_after_third_event(step: int, orch: ReplyOrchestrator, queue) -> None:
        # 第三次事件之后压出一份总结（模拟后台压缩完成）；第四次重建才读到它
        if step == 3:
            _seed_summary(orch, SUMMARY_A)

    provider, rounds, _trims, starts = await _simulate(
        monkeypatch,
        events=events,
        warmup=WARMUP_MESSAGES,
        provider=provider,
        between_events=_seed_after_third_event,
    )

    _print_rounds("总结注入", rounds)
    # 注入总结的那一轮（第 4 个事件的首次请求）请求里必须看得到检查点
    inject_index = starts[3]
    checkpoint_messages = [
        message
        for message in provider.requests[inject_index]["messages"]
        if COMPACT_MARKER_OPEN in str(message.get("content", ""))
    ]
    assert checkpoint_messages, "重建点没有把历史总结注入请求"
    assert SUMMARY_A in checkpoint_messages[0]["content"]

    # 检查点排在最后一条聊天记录之后（否则整段历史跟着失效）
    request_messages = provider.requests[inject_index]["messages"]
    #: 注入发生在第 4 个事件的重建点，此刻队列里最新的一条就是第 4 条事件消息
    newest_history = f"msg#{WARMUP_MESSAGES + 4:04d}"
    history_index = max(
        index
        for index, message in enumerate(request_messages)
        if newest_history in str(message.get("content", ""))
    )
    assert _checkpoint_index(request_messages) > history_index, "检查点没有排在聊天记录之后"

    # 注入总结没有打断前缀：整段会话仍然全是纯追加
    assert [item["round"] for item in rounds if not item["pure_append"]] == []
    assert min(_hits(rounds)) >= INJECTED_BLOCK_HIT_FLOOR


async def test_summary_text_change_only_invalidates_after_the_checkpoint(monkeypatch):
    """同一队列状态下换一份总结：只有检查点及其之后失效，system + 聊天记录不变。

    走的是真实装配路径（``_prepare_agent_messages``），只是把两次装配摆在同一队列状态上
    对比——这正是「总结换版」时模型真正看到的两份请求。
    """
    provider = _SimProvider()
    orch = _make_orchestrator(provider)
    queue = _make_queue()
    for message_id in range(1, 7):
        queue.push(
            QUEUE_KEY,
            _group_message(
                message_id, f"msg#{message_id:04d}", user_id=_speaker_id(message_id)
            ),
            occurred_at=1_700_000_000 + message_id,
        )

    _seed_summary(orch, SUMMARY_A)
    _numbering, _copy, messages_a, *_ = await orch._prepare_agent_messages(
        _fake_event(), queue, QUEUE_KEY
    )
    _seed_summary(orch, SUMMARY_B)
    _numbering, _copy, messages_b, *_ = await orch._prepare_agent_messages(
        _fake_event(), queue, QUEUE_KEY
    )

    text_a = "\n".join(_serialize_message(message) for message in messages_a)
    text_b = "\n".join(_serialize_message(message) for message in messages_b)
    shared = _lcp_length(text_a, text_b)
    hit = shared / max(1, len(text_a))
    print(
        f"\n[总结换版] 共享前缀 {shared}/{len(text_a)}（hit={hit:.3f}）"
        f"，检查点下标 A={_checkpoint_index(messages_a)} B={_checkpoint_index(messages_b)}"
    )

    # 两份请求只有总结正文不同 → 前面的 system 与聊天记录必须逐字节相同
    history_len = len(
        "\n".join(_serialize_message(message) for message in messages_a[: _checkpoint_index(messages_a)])
    )
    assert shared >= history_len, (
        f"总结换版让聊天记录也跟着失效了：共享前缀 {shared} < 历史区间 {history_len}"
    )
    assert shared < len(text_a), "两份总结不同，检查点处必须出现分歧"
    # 分歧点落在检查点正文内部（不在 system / 聊天记录 / 尾部上下文里）
    checkpoint_a = _serialize_message(messages_a[_checkpoint_index(messages_a)])
    assert shared <= history_len + len(checkpoint_a)
    assert hit >= 0.90, f"总结换版把前缀打掉太多: hit={hit:.3f}"
