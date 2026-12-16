"""模拟真实会话下的前缀缓存命中率：守住 Agno 会话层「回放窗口纯追加」这件事。

仿真不是近似，是把业务代码原样跑起来（设施见 ``cache_sim_support.py``）：

* ``run_agno_turn`` + 真实 :class:`AgnoSessionStore`（SQLite 落在 ``tmp_path``）：
  历史回放、``known_prefix`` 水位线、``trim_history`` 裁剪都走业务代码；
* 编排器侧照 ``orchestrator_parts/agent_agno_turn.py``：system 提示词单独下发、
  每轮注入一个上下文块、只发水位线之后的增量、管线重建点算 ``known_prefix`` 再裁剪；
* 假 provider 记录每次 ``chat(messages, tools)`` 的**完整请求**，把工具表 +
  所有消息（role/content/tool_calls/tool_call_id）序列化成一段「提示词文本」，
  相邻两次请求求字符级最长公共前缀 LCP，命中率 = LCP / len(本次提示词)。

字符级 LCP 是 token 级前缀缓存的近似（两者都要求请求体头部逐字节相同、分界落在同一条
消息上），序列化口径固定，不影响结论。整体命中率按 ΣLCP / Σlen 汇总。

**稳态口径**：命中率 = 1 - 本次新增 / 整段提示词，所以冷启动那几轮（历史还短）天然低，
不代表前缀被破坏。稳态 = 非冷启动 + 没有发生「裁剪 / 工具表变化 / 窗口滑动」的重建事件
+ 回放历史已经攒到 ``STEADY_HISTORY`` 条。三个「本来就要掉一次命中」的事件轮单独统计。

修复前的样子（本文件最后一条用例把对照跑了出来）：Agno 的 ``get_messages(limit=N)``
取「最后 N 条」，会话一超过回放上限，窗口头部**每轮滑走几条** → 前缀每轮全灭，
命中率掉到只剩 system+工具表那一段（~0.04）。修复加了「超限时一次性裁到 70%」，
让窗口在两次裁剪之间回到纯追加。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from neobot_app.reply.agno_adapter.session import ENV_HISTORY_MESSAGES, AgnoSessionStore

try:  # pytest 里按包导入；直接 python 跑这个文件时退回同目录导入
    from .cache_sim_support import SessionSimulator
except ImportError:  # pragma: no cover - 只有手工直接运行时走到
    from cache_sim_support import SessionSimulator  # type: ignore[no-redef]

#: 稳态门槛：回放历史攒到这么多条之后才看命中率（冷启动的算术下限，见模块文档）
STEADY_HISTORY = 80
#: 稳态相邻请求的命中率下限
STEADY_MIN_HIT = 0.95
#: 整体命中率下限（ΣLCP / Σlen，去掉冷启动那一次请求）
OVERALL_MIN_HIT = 0.85


def _simulator(
    tmp_path: Path, monkeypatch, *, cap: int | None = None, **kwargs
) -> SessionSimulator:
    """一份独立会话库 + 一台仿真器；``cap`` 通过 ``NEOBOT_AGNO_HISTORY_MESSAGES`` 收窄。

    ``cap`` 必须在 ``run_agno_turn`` 之前生效：``build_agno_agent`` 每次建 Agent 时读
    ``history_messages_limit()``，所以 monkeypatch 环境变量能直接改变回放上限。
    ``cap=None`` 时显式清掉环境变量，用默认的 500（避免开发机上残留的配置干扰）。
    """
    if cap is None:
        monkeypatch.delenv(ENV_HISTORY_MESSAGES, raising=False)
    else:
        monkeypatch.setenv(ENV_HISTORY_MESSAGES, str(cap))
    store = AgnoSessionStore(path=tmp_path / "agno" / "sessions.db", enabled=True)
    return SessionSimulator(store, **kwargs)


def _describe(sim: SessionSimulator) -> str:
    """失败时贴出来的逐请求明细（命中率序列 + 事件标签 + 增量/重发条数）。"""
    lines = [sim.series_text()]
    for record in sim.records:
        if record.transient:
            hit = "cold" if record.hit is None else f"{record.hit:.3f}"
            lines.append(
                f"  {record.index}: hit={hit} tags={sorted(record.tags)} "
                f"hist={record.detail['history_count']} delta={record.detail['delta_count']} "
                f"resent={record.detail['resent_count']}"
            )
    return "\n".join(lines)


async def _burst(
    sim: SessionSimulator, *, turns: int, start: int = 0, new_pipeline: bool = False
) -> int:
    """跑一段「一条管线里的连续对话」；返回下一个回合号。

    ``new_pipeline=True`` 表示这段之前管线被重建过（挂起静默超时 / 新事件）：
    真实代码里群聊管线回复完是**挂起等新消息**（默认 4 小时静默才结束），
    所以重建比回合稀疏得多——一条管线能连着覆盖很多轮。
    """
    for index in range(turns):
        turn = start + index
        await sim.reply_event(
            f"第{turn}条群友消息：帮我看看这个报错是什么意思呀（日志 id {turn}）",
            new_pipeline=new_pipeline and index == 0,
        )
    return start + turns


# ── 1. 冷启动 + 多轮工具调用：稳态窗口纯追加 ──────────────────────


async def test_cold_start_then_steady_tool_turns_keep_the_prefix(tmp_path, monkeypatch):
    """冷启动之后，每轮「用户消息 + 上下文块 + 工具调用 + 工具结果」只追加不改头部。"""
    sim = _simulator(tmp_path, monkeypatch)  # 默认上限 500，跑不满，全程不该触发裁剪
    await _burst(sim, turns=30)
    print(sim.series_text())

    steady = sim.steady_records(min_history=STEADY_HISTORY)
    steady_min = sim.steady_min_hit(min_history=STEADY_HISTORY)
    overall = sim.overall_hit()

    # 没有裁剪、没有滑窗、没有工具表变化：全程都是纯追加
    assert sim.trim_events == 0
    assert not sim.transient_records(), _describe(sim)
    # 冷启动那一次请求没有上一次可比；第二次开始才有命中率
    assert sim.records[0].hit is None
    # 稳态相邻请求命中率下限
    assert len(steady) >= 20, _describe(sim)
    assert steady_min >= STEADY_MIN_HIT, f"稳态最低命中率 {steady_min:.4f} < {STEADY_MIN_HIT}\n{_describe(sim)}"
    # 整体（去掉冷启动那一次请求）
    assert overall >= OVERALL_MIN_HIT, f"整体命中率 {overall:.4f} < {OVERALL_MIN_HIT}\n{_describe(sim)}"
    # 每轮只发新增：增量条数 ≤ 3（用户消息 + 上下文块 + 工具轮之后的收尾块）
    assert max(record.detail["delta_count"] for record in sim.records) <= 3
    assert all(record.detail["resent_count"] == 0 for record in sim.records[1:])
    # 命中率随历史变长收敛到 1（最后一段 > 0.98）
    assert sim.records[-1].hit >= 0.98, _describe(sim)


# ── 2. 撞上限 → 一次性裁剪 → 恢复，而且不再每轮滑窗 ────────────────


async def test_crossing_the_history_cap_trims_once_then_never_slides_again(tmp_path, monkeypatch):
    """超过回放上限时裁一次到 70%，之后窗口纯追加；旧行为是每轮滑一格。

    上限收到 120（``NEOBOT_AGNO_HISTORY_MESSAGES``）让长会话快速撞到它。
    每段 3 轮（18 条消息）重建一次管线，与真实「回复完挂起、静默超时才重建」同形。
    """
    sim = _simulator(tmp_path, monkeypatch, cap=120)
    turn = 0
    for burst_index, turns in enumerate([3, 3, 3, 3, 3, 3, 3, 6]):
        turn = await _burst(sim, turns=turns, start=turn, new_pipeline=burst_index > 0)
    print(sim.series_text())

    trim_records = [record for record in sim.records if "trim" in record.tags]
    assert len(trim_records) >= 1, f"长会话撞上限后应当裁剪（一次裁到 70%）\n{_describe(sim)}"
    assert all(record.detail["resent_count"] == 0 for record in trim_records), _describe(sim)

    # 掉命中的请求只能出现在「裁剪当轮」（一次性失配），之后立刻回到纯追加高命中
    dropped = [
        record
        for record in sim.records
        if record.hit is not None
        and record.hit < STEADY_MIN_HIT
        and record.detail["history_count"] >= STEADY_HISTORY
    ]
    assert dropped, _describe(sim)
    assert [record.index for record in dropped] == [record.index for record in trim_records], _describe(sim)
    assert all(record.hit < 0.1 for record in dropped)  # 裁剪当轮掉到只剩 system + 工具表

    # 每一次裁剪之后：紧接着的请求就恢复 ≥0.95，而且全程不再有「每轮滑窗」
    for trimmed in trim_records:
        after = sim.records[trimmed.index + 1:]
        if len(after) < 2:
            continue
        assert after[0].hit >= STEADY_MIN_HIT, _describe(sim)
        assert "trim" not in after[0].tags
    assert not [record for record in sim.records if "slide" in record.tags], _describe(sim)

    # 稳态最低命中率与整体命中率
    steady_min = sim.steady_min_hit(min_history=STEADY_HISTORY)
    overall = sim.overall_hit()
    assert steady_min >= STEADY_MIN_HIT, f"稳态最低 {steady_min:.4f}\n{_describe(sim)}"
    assert overall >= OVERALL_MIN_HIT, f"整体 {overall:.4f} < {OVERALL_MIN_HIT}\n{_describe(sim)}"


# ── 3. 裁剪之后重建管线：known_prefix 的头部容错 ───────────────────


async def test_rebuild_after_trim_tolerates_the_trimmed_head(tmp_path, monkeypatch):
    """裁剪过之后重建管线：窗口头部含已被裁掉的老消息，``known_prefix`` 不再整段失配。

    ``known_prefix_length`` 返回窗口坐标（最后一个命中的窗口消息位置 + 1），
    被裁掉的老消息跳过但不重发、也不把水位线顶到别的消息上：重建当轮
    ``resent_count == 0``、命中率照常 ≥0.95。
    """
    sim = _simulator(tmp_path, monkeypatch, cap=120)
    turn = 0
    for burst_index in range(5):
        turn = await _burst(sim, turns=8, start=turn, new_pipeline=burst_index > 0)
    print(sim.series_text())

    trims = [record for record in sim.records if "trim" in record.tags]
    assert len(trims) >= 2, _describe(sim)
    first_trim = trims[0]

    # 第一次裁剪前的窗口与会话一一对齐 → 重建点干净
    clean_rebuilds = [
        record
        for record in sim.records
        if "rebuild" in record.tags and record.index < first_trim.index
    ]
    assert clean_rebuilds
    assert all(record.detail["resent_count"] == 0 for record in clean_rebuilds), _describe(sim)
    assert all(record.hit >= STEADY_MIN_HIT for record in clean_rebuilds if record.index > 0)

    # 裁剪之后的所有重建点：窗口头部是已被裁掉的老消息，但匹配与水位线仍然干净
    later_rebuilds = [
        record
        for record in sim.records
        if "rebuild" in record.tags and record.index > first_trim.index
    ]
    assert later_rebuilds, _describe(sim)
    for record in later_rebuilds:
        known = record.detail["known_prefix"]
        window = record.detail["window_count"]
        assert known is not None and known > 0, (
            f"known_prefix 返回 {known}：头部被裁就整段失配（修复前返回 0）\n{_describe(sim)}"
        )
        # 水位线（窗口坐标）= 窗口里已见的条数：其后的部分才是本轮增量
        assert record.detail["delta_count"] == window - known, _describe(sim)
        # 没有把已见消息当新增重发
        assert record.detail["resent_count"] == 0, _describe(sim)
        if "trim" not in record.tags:
            assert record.hit >= STEADY_MIN_HIT, _describe(sim)

    # 全程任何一轮都没有「已见内容重发」
    assert all(record.detail["resent_count"] == 0 for record in sim.records[1:]), _describe(sim)


# ── 4. 工具表变化的代价：只影响当轮 ────────────────────────────────


async def test_tool_table_change_costs_exactly_one_request(tmp_path, monkeypatch):
    """技能按需加载改了工具表 → 只有当轮那一个请求从头重算，之后照旧命中。"""
    sim = _simulator(tmp_path, monkeypatch)
    turn = await _burst(sim, turns=10)
    sim.set_tools(["send_reply", "skills__load_tools", "web_search"])  # 技能加载：工具表变了
    turn = await _burst(sim, turns=1, start=turn)
    await _burst(sim, turns=9, start=turn)
    print(sim.series_text())

    changed = [record for record in sim.records if "tools" in record.tags]
    # 工具表一变：当轮第一枪从头重算（tools 在 system 之前，后面全部失效）
    assert len(changed) == 1, _describe(sim)
    assert changed[0].hit < 0.1, _describe(sim)

    # 紧接着的请求（同轮收尾 + 之后的每一轮）照旧高命中
    tail = sim.records[changed[0].index + 1:]
    assert tail, _describe(sim)
    assert min(record.hit for record in tail) >= STEADY_MIN_HIT, _describe(sim)
    assert not [record for record in tail if record.transient], _describe(sim)
    # 整体仍然高命中（一次工具表变化摊到 40 个请求上）
    assert sim.overall_hit() >= OVERALL_MIN_HIT, _describe(sim)


# ── 5. 对照：没有裁剪时（修复前）窗口每轮滑一格 ────────────────────


async def test_without_trim_the_replay_window_slides_on_every_request(tmp_path, monkeypatch):
    """关掉裁剪 = 复现修复前的行为：撞上限之后**每个请求**都滑窗，且永远回不去。

    这条用例是上面几条断言的对照组：同样的会话、同样的请求数，只要没有
    ``trim_history``，命中率就永久掉到 system+工具表那一段（~0.04），
    上面「裁剪后每个请求 ≥0.95」的断言因此有判别力。
    """
    sim = _simulator(tmp_path, monkeypatch, cap=120, trim_enabled=False)
    turn = 0
    for burst_index, turns in enumerate([3, 3, 3, 3, 3, 3, 3, 6]):
        turn = await _burst(sim, turns=turns, start=turn, new_pipeline=burst_index > 0)
    print(sim.series_text())

    assert sim.trim_events == 0
    slid = [record for record in sim.records if "slide" in record.tags]
    assert len(slid) >= 10, _describe(sim)
    # 撞上限之后没有一次请求能回到高命中（旧行为：窗口头部每轮滑走几条）
    tail = sim.records[slid[0].index:]
    assert len(tail) >= 10
    assert max(record.hit for record in tail) < 0.1, _describe(sim)
    assert sim.records[-1].hit < 0.1, _describe(sim)
    # 掉到只剩 system + 工具表那一段：整体命中率被这一长串滑窗拖垮
    assert sim.overall_hit() < 0.7, _describe(sim)


# ── 单独运行：把仿真报告打印出来（pytest 之外也能看数字） ──────────


async def _report() -> dict[str, dict[str, float | int]]:
    """跑一遍各场景，返回数字汇总（供 ``python test_cache_hit_simulation.py`` 打印）。"""
    import tempfile

    report: dict[str, dict[str, float | int]] = {}

    def _run(cap: int | None, **kwargs) -> SessionSimulator:
        os.environ[ENV_HISTORY_MESSAGES] = str(cap) if cap is not None else "500"
        store = AgnoSessionStore(path=Path(tempfile.mkdtemp()) / "sessions.db", enabled=True)
        return SessionSimulator(store, **kwargs)

    async def _scenario(name: str, sim: SessionSimulator, bursts: list[int]) -> None:
        turn = 0
        for index, turns in enumerate(bursts):
            turn = await _burst(sim, turns=turns, start=turn, new_pipeline=index > 0)
        print(f"--- {name}")
        print(sim.series_text())
        report[name] = {
            "requests": len(sim.records),
            "trims": sim.trim_events,
            "overall": round(sim.overall_hit(), 4),
            "steady_min": round(sim.steady_min_hit(min_history=STEADY_HISTORY), 4),
            "lowest": round(sim.lowest_hit(), 4),
        }

    await _scenario("cold_start_steady", _run(None), [30])
    await _scenario("cap_then_trim", _run(120), [3, 3, 3, 3, 3, 3, 3, 6])
    await _scenario("rebuild_after_trim", _run(120), [8, 8, 8, 8, 8])
    await _scenario("no_trim_old_behaviour", _run(120, trim_enabled=False), [3, 3, 3, 3, 3, 3, 3, 6])
    return report


if __name__ == "__main__":  # pragma: no cover - 手工运行时看数字用
    summary = asyncio.run(_report())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
