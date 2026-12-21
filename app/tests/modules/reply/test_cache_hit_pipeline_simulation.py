"""端到端全量缓存命中率仿真：真实管线 + 模拟工具/审查/压缩/裁剪。

只保留这一个用例：一条活跃群聊，在「群友刷屏 + 队列 200 条窗口滚动 + 历史压缩 +
上下文超限自动总结 + Agno 回放上限裁剪 + 各种工具调用」同时发生的情况下，量真正发给
模型的请求前缀命中率，并断言所有前缀断裂都只来自「本来就要付一次代价」的事件。

覆盖的真实路径
--------------
* 提示词装配：system + 聊天记录（真实 role_messages 渲染，跨轮编号稳定）+ 历史总结检查点
  + 尾部上下文（群档案每轮重取快照、内容会变但位置在历史之后）；
* 工具调用：
  - ``send_reply`` + ``ai_reply_check``：先拿到 ``review_required`` 再带 segments 确认发送；
  - ``skills__load_tools`` 按需加载两个延迟技能，随后真的调用它们（模拟工具返回内容）；
  - ``wait``：等待期间真的推进一条新群消息，回执里带上新消息文本；
  - ``manage_willing_config``：触发自动审查的**模型调用**（假 provider 返回模拟 JSON 放行）；
  - ``cancel``：取消事件（不发消息）；
* 自动压缩：
  - 历史滚动压缩（背景任务调用模型生成摘要；摘要多版更新后作为检查点注入聊天记录之后）；
  - 上下文窗口 80% 自动总结（压缩较早消息 → 仍超 60% → 完整总结 + 清空 Agno 会话）；
  - Agno 会话超回放上限时 ``trim_history`` 一次裁到 70%；
* 队列 200 条窗口滚动后，压缩视图补回未覆盖的淘汰条目（编号必须稳定）。

假 provider 同时承接三类调用：主对话、自动审查（返回模拟 JSON 结论）、压缩总结
（返回模拟摘要正文）；只有主对话请求计入前缀命中率（与真实 Magpie caller 分组一致）。
"""

from __future__ import annotations

import asyncio
import json
import re
import statistics

from .cache_pipeline_sim_harness import (
    _ScriptedProvider,
    _hits,
    _install_no_suspend,
    _lcp_report,
    _print_rounds,
    _run_event,
    _spy_trims,
)
from .cache_pipeline_sim_support import (
    QUEUE_KEY,
    STEADY_HIT_FLOOR,
    WARMUP_MESSAGES,
    _FakeCredentialManager,
    _FakeSkillManager,
    _group_message,
    _make_chat,
    _make_orchestrator,
    _make_queue,
    _speaker_id,
)

#: 仿真里群友在两次事件之间刷屏的条数（把 200 条队列窗口滚起来）
FLOOD_BETWEEN_EVENTS = 20
#: 事件数：足够跨过队列滑窗、历史压缩、回放上限裁剪、上下文自动总结
EVENTS = 24
#: Agno 会话回放上限（压小让长会话更快撞线，走真实 trim_history）
HISTORY_CAP = 160


async def _flush_compaction(orch) -> None:
    """等待后台历史压缩任务收尾（假 provider 即时应答，确定性地推进仿真）。"""
    tasks = [task for task in orch._history_compaction_tasks().values() if not task.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _event_plan(step: int) -> tuple[str, str]:
    """第 step 个事件的触发消息文本（类型 + 唯一编号）。"""
    if step == 2:
        return f"TRIGGER::TOOLS::{step:04d} 帮我用技能整理一下", "TOOLS"
    if step == 4:
        return f"TRIGGER::CANCEL::{step:04d} 这条不用回", "CANCEL"
    return f"TRIGGER::CHAT::{step:04d} 群里聊到哪了，帮我看看", "CHAT"


async def test_full_environment_cache_hit_rate_for_one_active_group(monkeypatch):
    """活跃群全量仿真：各种工具/自动压缩/裁剪都在跑，前缀命中率保持高位。"""
    monkeypatch.setenv("NEOBOT_AGNO_HISTORY_MESSAGES", str(HISTORY_CAP))
    _install_no_suspend(monkeypatch)

    from neobot_app.reply.orchestrator_parts.skill_activation_state import clear_all

    clear_all()

    queue = _make_queue()
    skill_manager = _FakeSkillManager()
    provider = _ScriptedProvider(queue=queue)
    chat = _make_chat(
        ai_reply_check=True,
        history_compaction_enabled=True,
        history_compaction_keep_messages=60,
        history_compaction_target_chars=10000,
    )
    orch = _make_orchestrator(
        provider,
        skill_manager=skill_manager,
        chat=chat,
        credential_manager=_FakeCredentialManager(),
        willing_service=object(),
    )
    trims = _spy_trims(monkeypatch, provider)
    # 前 16 个事件的历史滚动压缩先失败：淘汰条目未被总结覆盖，重建时会被补回渲染
    # （编号必须保持稳定）；之后恢复成功，验证多版摘要滚动注入不会打断前缀。
    provider.fail_history_compaction = True

    # 预热：群里本来就在聊（Bot 只是被后来的一条消息触发）
    for index in range(WARMUP_MESSAGES):
        message_id = index + 1
        queue.push(
            QUEUE_KEY,
            _group_message(
                message_id, f"msg#{message_id:04d}", user_id=_speaker_id(message_id)
            ),
            occurred_at=1_700_000_000 + message_id,
        )

    rewrite_round: int | None = None
    try:
        for step in range(1, EVENTS + 1):
            text, _kind = _event_plan(step)
            if step == 3:
                # 早期把上下文窗口压小：逼出一次 80%/60% 自动压缩链（完整总结会覆盖
                # 当时已入队的条目）；后面新入队的消息不在覆盖集里，队列滑窗时淘汰
                # 出来的就是「未覆盖的淘汰条目」，必须被补回渲染且编号稳定。
                provider.arm_context_rewrite()
                rewrite_round = len(provider.requests)
            await _run_event(orch, queue, 100 + step, text=text)
            await _flush_compaction(orch)
            if step == 16:
                # 队列窗口此时已经滚过（之前失败的压缩留下未覆盖的淘汰条目），
                # 从这里开始历史压缩恢复成功，验证多版摘要滚动更新
                provider.fail_history_compaction = False

            # 两次事件之间群友刷屏：队列 200 条窗口开始滚动，历史压缩缓冲持续堆积
            base = 100000 + step * 1000 + 7
            for offset in range(FLOOD_BETWEEN_EVENTS):
                message_id = base + offset
                queue.push(
                    QUEUE_KEY,
                    _group_message(
                        message_id,
                        f"filler msg #{message_id}",
                        user_id=_speaker_id(message_id),
                    ),
                    occurred_at=1_700_000_000 + message_id,
                )
    finally:
        await _flush_compaction(orch)
        await orch.shutdown()

    # ── 1. 各种工具 / 模型调用路径真的被走到，且拿到模拟内容 ──
    executed = {name for name, _args in skill_manager.executed}
    assert {"sim_deferred__work", "sim_search__query"} <= executed, (
        f"延迟技能工具没有被真正执行: {skill_manager.executed}"
    )
    assert any(
        name == "sim_deferred__work" and args.get("task") == "整理群聊要点"
        for name, args in skill_manager.executed
    )
    tool_texts = "\n".join(provider.tool_contents())
    assert "模拟技能结果：已整理要点" in tool_texts
    assert "模拟搜索结果：关于「前缀缓存命中率」命中 2 条资料" in tool_texts
    assert "review_required" in tool_texts, "ai_reply_check 的确认回执没有出现"
    assert "已发送" in tool_texts, "send_reply 确认后没有成功发送回执"
    assert "等待了 1 秒，期间收到新消息" in tool_texts
    assert "等待期间新到达的消息" in tool_texts
    assert "当前全局回复意愿系数配置" in tool_texts, "manage_willing_config 没有执行成功"

    # 自动审查（模型调用）：至少一次，且拿到模拟的放行 JSON
    assert provider.review_calls >= 1, "自动审查的模型调用没有触发"
    assert any(
        call["kind"] == "review"
        and '"action": "willing_config"' in str(call["messages"][-1].get("content", ""))
        for call in provider.aux_calls
    )

    # 自动压缩（模型调用）：历史滚动压缩 + 上下文超限完整总结都走同一个压缩模型调用
    compaction_calls = [call for call in provider.aux_calls if call["kind"] == "compact"]
    assert len(compaction_calls) >= 4, f"成功的压缩调用次数过少: {len(compaction_calls)}"
    assert any(call["kind"] == "compact_failed" for call in provider.aux_calls), (
        "用例前提：历史滚动压缩应当先失败过（留下未覆盖的淘汰条目）"
    )
    # 上下文超限链：compact_messages（保留尾部）+ compact_all_messages（完整总结）
    assert any(
        "Conversation to compact:" in str(call["messages"][-1].get("content", ""))
        for call in compaction_calls
    )
    # 回放上限裁剪真的发生过
    assert trims, "长会话没有撞到 Agno 回放上限（trim_history 一次都没裁）"

    # 历史滚动总结真的进入了提示词，且至少陷入两个版本的摘要
    summary_versions: set[str] = set()
    for request in provider.requests:
        for message in request["messages"]:
            content = str(message.get("content") or "")
            if "<compacted-summary>" in content:
                match = re.search(r"模拟压缩摘要（第 (\d+) 版）", content)
                if match:
                    summary_versions.add(match.group(1))
    assert len(summary_versions) >= 2, (
        f"历史总结应当多版滚动并注入提示词，实际只有版本 {sorted(summary_versions)}"
    )

    # ── 2. 编号稳定（滑窗 + 压缩视图补回淘汰条目） ──
    line_pattern = re.compile(r"\[msg_id=(\d+)\] (\d+):")
    seen_numbers: dict[str, int] = {}
    for request in provider.requests:
        for message in request["messages"]:
            for msg_id, number in line_pattern.findall(str(message.get("content") or "")):
                previous = seen_numbers.setdefault(msg_id, int(number))
                assert previous == int(number), (
                    f"消息 {msg_id} 的编号在跨轮渲染中发生了变化: {previous} → {number}"
                )
    assert len(seen_numbers) > 200, "用例前提：队列窗口应当已经滚动并渲染过淘汰条目"

    # ── 3. 前缀命中率：所有断裂都只能来自「本来就要付一次代价」的事件 ──
    rounds = _lcp_report(provider.prompts)
    _print_rounds("全量仿真", rounds)
    assert len(provider.requests) >= EVENTS * 2, "每个事件至少应有两轮模型调用"

    tool_arrays = [
        json.dumps(request["tools"], ensure_ascii=False, sort_keys=True, default=str)
        for request in provider.requests
    ]
    tool_change_rounds = {
        index
        for index in range(1, len(tool_arrays))
        if tool_arrays[index] != tool_arrays[index - 1]
    }
    trim_rounds = {count for count, _removed in trims}
    allowed_breaks: set[int] = set(tool_change_rounds) | set(trim_rounds)
    if rewrite_round is not None:
        allowed_breaks.add(rewrite_round)

    broken = [item for item in rounds if not item["pure_append"]]
    unexpected = [item for item in broken if item["round"] not in allowed_breaks]
    assert not unexpected, (
        "出现了不该有的前缀断裂（非工具表变化/非裁剪/非自动总结重置）: "
        f"{[(item['round'], round(item['hit'], 3), item['length']) for item in unexpected]}"
    )
    assert broken, "用例前提：仿真里应当至少发生一次代价事件"

    # 除代价事件外的每一轮都必须是纯追加；命中率 = 上一轮长度 / 本轮长度，
    # 所以一次追加较大的上下文块/多条刷屏时单轮数字会略低（增量成本，不是前缀断裂）。
    steady = [
        item
        for item in rounds
        if item["round"] not in allowed_breaks and item["length"] >= 6000
    ]
    assert steady, "没有足够的稳态请求用于断言"
    assert min(_hits(steady)) >= 0.65, (
        f"纯追加轮的命中率过低（追加体积异常大）: "
        f"{[(item['round'], round(item['hit'], 3)) for item in steady if item['hit'] < 0.65]}"
    )
    assert statistics.median(_hits(steady)) >= 0.90, (
        f"稳态命中率中位数过低: {statistics.median(_hits(steady)):.3f}"
    )
    assert statistics.mean(_hits(steady)) >= 0.88, (
        f"稳态命中率均值过低: {statistics.mean(_hits(steady)):.3f}"
    )

    # 每次代价事件之后必须立刻恢复（不会陷进「每轮滑窗/整段重发」）
    for break_item in broken:
        following = next(
            (
                item
                for item in rounds
                if item["round"] == break_item["round"] + 1
                and item["round"] not in allowed_breaks
            ),
            None,
        )
        if following is not None:
            assert following["hit"] >= STEADY_HIT_FLOOR, (
                f"代价事件后一轮没有恢复命中率: round={following['round']} "
                f"hit={following['hit']:.3f}"
            )

    # 整体命中率（ΣLCP / Σlen，权重口径接近真实 token 计费）
    total_lcp = sum(item["lcp"] for item in rounds)
    total_len = sum(item["length"] for item in rounds)
    overall = total_lcp / max(1, total_len)
    print(f"\n[全量仿真] 整体命中率 ΣLCP/Σlen = {overall:.3f}，代价事件: "
          f"tools={sorted(tool_change_rounds)} trims={sorted(trim_rounds)} rewrite={rewrite_round}")
    assert overall >= 0.70, f"整体命中率过低: {overall:.3f}"
    # 最后一段（全部机制都跑过之后）应当稳定在高位纯追加（单轮追加较大块时允许略低）
    tail = [item for item in rounds[-8:] if item["round"] not in allowed_breaks]
    assert tail and min(_hits(tail)) >= 0.85, (
        f"收尾阶段命中率没有稳定在高位: {[round(item['hit'], 3) for item in tail]}"
    )
    assert statistics.mean(_hits(rounds)) >= 0.75
    # 单轮增长不得出现「整段历史重发」式翻倍
    lengths = [item["length"] for item in rounds]
    growth = [lengths[index] - lengths[index - 1] for index in range(1, len(lengths))]
    assert max(growth) < max(lengths) / 2, (
        f"出现整段历史重发式膨胀: max_growth={max(growth)} max_len={max(lengths)}"
    )

    # ── 4. 压缩视图补回「未覆盖的淘汰条目」：同一消息跨重建编号必须稳定 ──
    # 主仿真里自动压缩恢复了滚动总结后淘汰条目很快被覆盖；这里再用一个小的
    # 队列重建场景，直接盯住「未覆盖淘汰条目被补回渲染」时的编号稳定性。
    from types import SimpleNamespace

    from neobot_app.reply.event import ReplyEvent
    from neobot_app.runtime.history_summary import build_record

    mini_queue = _make_queue(max_size=12)
    for message_id in range(1, 16):
        mini_queue.push(
            QUEUE_KEY,
            _group_message(
                message_id, f"mini#{message_id}", user_id=_speaker_id(message_id)
            ),
            occurred_at=1_700_000_000 + message_id,
        )
    pending_ids = {
        entry.message.message_id
        for entry in mini_queue.pending_evicted_entries(QUEUE_KEY)
        if entry.message is not None and entry.message.message_id is not None
    }
    assert pending_ids, "用例前提：小队列应当有被淘汰的条目"
    mini_orch = _make_orchestrator(
        _ScriptedProvider(),
        chat=_make_chat(
            history_compaction_enabled=True,
            history_compaction_keep_messages=2,
        ),
    )
    try:
        assert mini_orch._history_summary_store().save(
            build_record(
                queue_key=QUEUE_KEY,
                summary="模拟历史摘要：更早的群聊已经压缩。",
                covered_keys=[],
                max_covered_message_id=None,
                covered_count=0,
            )
        )

        def _fresh_event() -> ReplyEvent:
            event = ReplyEvent()
            event.conversation_ref = SimpleNamespace(kind="group", id=QUEUE_KEY)
            return event

        def _numbers_in(messages: list[dict]) -> dict[str, int]:
            found: dict[str, int] = {}
            for message in messages:
                for msg_id, number in line_pattern.findall(
                    str(message.get("content") or "")
                ):
                    if int(msg_id) in pending_ids:
                        found[msg_id] = int(number)
            return found

        _numbering_a, _copy_a, messages_a, *_ = await mini_orch._prepare_agent_messages(
            _fresh_event(), mini_queue, QUEUE_KEY
        )
        _numbering_b, _copy_b, messages_b, *_ = await mini_orch._prepare_agent_messages(
            _fresh_event(), mini_queue, QUEUE_KEY
        )
        numbers_a = _numbers_in(messages_a)
        numbers_b = _numbers_in(messages_b)
        assert set(numbers_a) == {str(msg_id) for msg_id in pending_ids}, (
            "未覆盖的淘汰条目没有被压缩视图补回聊天记录"
        )
        assert numbers_a == numbers_b, (
            f"淘汰条目在两次重建之间被重新编号: {numbers_a} -> {numbers_b}"
        )
    finally:
        await mini_orch.shutdown()

