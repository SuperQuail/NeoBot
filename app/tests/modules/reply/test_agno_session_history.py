"""历史归属契约：对话历史归 Agno session，NeoBot 每轮只喂增量。

守住四件事：

1. ``build_agno_agent`` 的会话契约（有 db 才持有历史，且没有 db 时四项全关）；
2. 同一 session 的第二轮请求上下文包含第一轮（由 Agno 历史提供）；
3. 本轮新增消息不会被重复注入（增量只发一次）；
4. 不同会话键不串历史，工具结果在下一轮可见。
"""

from __future__ import annotations

import json

import pytest

from neobot_app.reply.agno_adapter.model import AgnoNeoBotModel
from neobot_app.reply.agno_adapter.session import (
    AgnoSessionStore,
    dict_signature,
    known_prefix_length,
    session_id_for,
)
from neobot_app.reply.agno_adapter.tools import AgnoToolBridge, agent_history_policy, build_agno_agent
from neobot_app.reply.agno_adapter.turn import collect_new_messages, run_agno_turn


class _Provider:
    """按脚本回答；记录每次模型调用收到的完整入参。"""

    model = "session-test"
    registered_key = ""

    def __init__(self, script: list[dict]) -> None:
        self.script = list(script)
        self.calls: list[list[dict]] = []

    async def chat(self, messages, tools=None):
        self.calls.append(list(messages))
        if self.script:
            return self.script.pop(0)
        return {"role": "assistant", "content": "收到"}


class _Executor:
    def __init__(self, names: list[str]) -> None:
        self._names = names
        self.executed: list[str] = []

    def definitions(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": name,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name in self._names
        ]

    async def execute(self, name: str, args: dict):
        self.executed.append(name)
        return f"{name}-result"


def _tool_call_response(call_id: str, name: str) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}
        ],
    }


def _contents(request: list[dict]) -> list[str]:
    return [str(message.get("content") or "") for message in request]


def _tool_texts(request: list[dict]) -> list[str]:
    return [
        str(message.get("content") or "")
        for message in request
        if message.get("role") == "tool"
    ]


@pytest.fixture()
def store(tmp_path):
    """每个用例一份独立的会话库（conftest 已隔离，这里再显式给一个可断言的实例）。"""
    return AgnoSessionStore(path=tmp_path / "agno" / "sessions.db", enabled=True)


# ── 1. 契约 ────────────────────────────────────────────────────────


def _fake_model() -> AgnoNeoBotModel:
    return AgnoNeoBotModel(id="session-test", name="session-test", provider_adapter=None)


async def test_agent_owns_history_when_session_db_is_available(store):
    agent = build_agno_agent(
        model=_fake_model(), tools=[], max_tool_turns=1, db=store.db, system_prompt="系统提示词"
    )
    policy = agent_history_policy(agent)

    assert policy["db"] is store.db
    assert policy["add_history_to_context"] is True
    assert policy["store_history_messages"] is True
    assert policy["store_tool_messages"] is True
    # 一次 run 只跑一轮模型调用，Agno 默认的「最近 3 次 run」会把历史截断
    assert policy["num_history_messages"] and policy["num_history_messages"] > 3
    # 提示词每轮下发但不落历史
    assert getattr(agent.system_message, "add_to_agent_memory", True) is False


async def test_agent_holds_no_history_without_session_db():
    """关闭会话持久化时退回旧契约：Agno 不持有历史，编排器每轮全量注入。"""
    agent = build_agno_agent(model=_fake_model(), tools=[], max_tool_turns=1)

    policy = agent_history_policy(agent)

    assert policy["db"] is None
    assert policy["add_history_to_context"] is False
    assert policy["store_history_messages"] is False
    assert policy["store_tool_messages"] is False


# ── 2/3. 同会话两轮：历史由 Agno 提供，增量不重复注入 ──────────────


async def test_second_turn_gets_first_turn_from_session_history(store):
    provider = _Provider([
        {"role": "assistant", "content": "第一轮回答"},
        {"role": "assistant", "content": "第二轮回答"},
    ])
    session_id = session_id_for("group-1")

    first = await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "第一轮提问"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        system_prompt="系统提示词",
        session_id=session_id,
        session_store=store,
    )
    second = await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "第二轮提问"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        system_prompt="系统提示词",
        session_id=session_id,
        session_store=store,
    )

    # 第一轮：system（每轮下发，不落历史）+ 本轮增量
    assert _contents(provider.calls[0]) == ["系统提示词", "第一轮提问"]
    # 第二轮：system（每轮下发）+ 历史（第一轮问+答）+ 本轮增量
    assert _contents(provider.calls[1]) == ["系统提示词", "第一轮提问", "第一轮回答", "第二轮提问"]
    # 本轮新增消息没有被重复注入（只出现一次）
    assert _contents(provider.calls[1]).count("第二轮提问") == 1
    assert _contents(provider.calls[1]).count("第一轮提问") == 1
    # 新产出的消息来自 run_output.messages，且不含历史与本轮输入
    assert [m["content"] for m in collect_new_messages(second)] == ["第二轮回答"]
    assert [m["role"] for m in collect_new_messages(first)] == ["assistant"]


async def test_tool_result_is_visible_on_next_turn(store):
    provider = _Provider([_tool_call_response("call-1", "probe_tool")])
    session_id = session_id_for("group-tools")
    executor = _Executor(["probe_tool"])

    first = await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "跑个工具"}],
        bridge=AgnoToolBridge(executor),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )
    assert executor.executed == ["probe_tool"]
    produced = collect_new_messages(first)
    assert any(m.get("role") == "tool" and "probe_tool-result" in m["content"] for m in produced)

    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "接着来"}],
        bridge=AgnoToolBridge(_Executor(["probe_tool"])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )

    # 下一轮的请求上下文里带着上一轮的工具结果（session 历史提供）
    assert any("probe_tool-result" in text for text in _tool_texts(provider.calls[1]))
    # 工具结果没有被再注入一次
    assert max(text.count("probe_tool-result") for text in _contents(provider.calls[1])) == 1


async def test_concurrent_runs_on_one_session_do_not_corrupt_history(store):
    """同一会话的 run 按 session_id 串行化：两个并发 run 不会互相覆盖历史。"""
    import asyncio

    provider = _Provider([])
    session_id = session_id_for("group-concurrent")

    async def one(text: str) -> None:
        await run_agno_turn(
            provider=provider,
            messages=[{"role": "user", "content": text}],
            bridge=AgnoToolBridge(_Executor([])),
            max_tool_turns=1,
            session_id=session_id,
            session_store=store,
        )

    await asyncio.gather(one("并发一"), one("并发二"))

    signatures = await store.history_signatures(session_id)
    texts = [signature[1] for signature in signatures]
    assert "并发一" in texts and "并发二" in texts


# ── 4. 不同会话键不串历史 ──────────────────────────────────────────


async def test_different_queue_keys_do_not_share_history(store):
    provider = _Provider([])

    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "A 群的秘密"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        session_id=session_id_for("group-A"),
        session_store=store,
    )
    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "B 群的问题"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        session_id=session_id_for("group-B"),
        session_store=store,
    )

    assert _contents(provider.calls[1]) == ["B 群的问题"]
    assert session_id_for("group-A") != session_id_for("group-B")


# ── 增量水位线（编排器侧） ────────────────────────────────────────


def test_split_system_prompt_keeps_system_out_of_history():
    from neobot_app.reply.orchestrator_parts.agent_agno_turn import split_system_prompt

    messages = [
        {"role": "system", "content": "提示词"},
        {"role": "user", "content": "聊天记录"},
    ]
    prompt, skip = split_system_prompt(messages)

    assert prompt == "提示词"
    assert skip == 1
    assert split_system_prompt([{"role": "user", "content": "x"}]) == (None, 0)


def test_turn_delta_sends_only_new_messages():
    from neobot_app.reply.orchestrator_parts.agent_agno_turn import _turn_delta

    messages = [
        {"role": "system", "content": "提示词"},
        {"role": "user", "content": "旧消息"},
        {"role": "user", "content": "新消息"},
    ]
    # 没有会话历史：退回全量注入（不含 system），水位线不推进
    delta, track = _turn_delta(messages, 1, sent_through=None)
    assert [m["content"] for m in delta] == ["旧消息", "新消息"]
    assert track is False
    # 有水位线：只发水位线之后的部分
    delta, track = _turn_delta(messages, 1, sent_through=2)
    assert [m["content"] for m in delta] == ["新消息"]
    assert track is True


async def test_known_prefix_matches_only_what_session_already_saw(store):
    provider = _Provider([])
    session_id = session_id_for("group-known")
    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "第一条"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )

    window = [
        {"role": "user", "content": "第一条"},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "第二条"},
    ]
    assert await store.known_prefix(session_id, window) == 2
    # 会话是空的全新对话：一条都不算「已见过」
    assert await store.known_prefix(session_id_for("group-unknown"), window) == 0
    # 空库文件不建库
    assert await AgnoSessionStore(path=store.path.parent / "missing.db").known_prefix(session_id, window) == 0


def test_known_prefix_length_stops_at_first_unknown_message():
    known = [dict_signature({"role": "user", "content": "a"})]
    window = [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]

    assert known_prefix_length(window, known) == 1
    assert known_prefix_length(window, []) == 0
    # 顺序错位就停：不能因为后面的消息「见过」就跳过中间那条新的
    assert known_prefix_length([{"role": "user", "content": "b"}], known) == 0


def test_known_prefix_length_matches_tool_results_by_call_id_not_rendering():
    """工具结果在 session 里是原文、队列重建后是包装回执，指纹必须按 call id 对齐。

    报告 2026-12-18：正文不一致会让匹配在第一条工具结果处 break，后续已入库的
    一整段被当增量重发 → 重复 tool_call_id → 上游 400。
    """
    assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "send_reply", "arguments": "{}"},
            }
        ],
    }
    known = [
        dict_signature(assistant),
        dict_signature({"role": "tool", "tool_call_id": "call-1", "content": "原始工具结果"}),
    ]
    window = [
        assistant,
        {
            "role": "tool",
            "tool_call_id": "call-1",
            # 队列重建时的包装形态：{"ok": true, "value": <原始结果>}
            "content": json.dumps({"ok": True, "value": "原始工具结果"}, ensure_ascii=False),
        },
        {"role": "user", "content": "真正的新消息"},
    ]

    assert known_prefix_length(window, known) == 2


async def test_known_prefix_after_rebuild_does_not_resend_tool_turn(store):
    """一次工具轮之后重建窗口：结果包装不同也不能把工具调用/回执当新消息重发。"""
    provider = _Provider([_tool_call_response("call-tool-1", "probe_tool")])
    session_id = session_id_for("group-tool-drift")
    first = await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "跑个工具"}],
        bridge=AgnoToolBridge(_Executor(["probe_tool"])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )
    produced = collect_new_messages(first)
    assistant = next(message for message in produced if message["role"] == "assistant")
    tool = next(message for message in produced if message["role"] == "tool")

    window = [
        {"role": "user", "content": "跑个工具"},
        assistant,
        {
            "role": "tool",
            "tool_call_id": tool["tool_call_id"],
            "name": "probe_tool",
            "content": json.dumps({"ok": True, "value": tool["content"]}, ensure_ascii=False),
        },
        {"role": "user", "content": "真正的新消息"},
    ]
    matched = await store.known_prefix(session_id, window)
    assert matched == 3
    assert [message["content"] for message in window[matched:]] == ["真正的新消息"]

    # 只发水位线之后的新消息：会话里不会再多出一份 call-tool-1。
    await run_agno_turn(
        provider=_Provider([]),
        messages=window[matched:],
        bridge=AgnoToolBridge(_Executor(["probe_tool"])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )
    signatures = await store.history_signatures(session_id)
    call_ids = [call_id for _role, _content, calls, _tid in signatures for call_id in calls]
    assert call_ids.count("call-tool-1") == 1


def test_known_prefix_length_tolerates_trimmed_head_messages():
    """会话被裁掉开头时：头部残留的老消息跳过，后面的命中部分照样算数。

    返回值是**窗口坐标**（最后一个命中的窗口消息的位置 + 1）：调用方直接把它当窗口
    切片下标，被跳过头部老消息也算「已见」，不会重发也不会错位。
    """
    known = [
        dict_signature({"role": "user", "content": "b"}),
        dict_signature({"role": "assistant", "content": "b 的回复"}),
    ]
    window = [
        {"role": "user", "content": "a"},  # 已经被 trim 掉的老消息（跳过但算已见）
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": "b 的回复"},
        {"role": "user", "content": "c"},  # 真正的新消息
    ]

    # 位置 0 未命中且尚未开始匹配 → 跳过；随后命中窗口位置 1、2 → 边界 3（窗口坐标）
    assert known_prefix_length(window, known) == 3
    # 匹配中断后的尾巴不算「已见过」：命中到窗口位置 1 的「b」就停 → 边界 2
    assert known_prefix_length(window, [dict_signature({"role": "user", "content": "b"})]) == 2
    # 一条都匹配不上（全是被裁掉的老消息）仍然是 0
    assert known_prefix_length(
        [{"role": "user", "content": "a"}, {"role": "user", "content": "z"}], known
    ) == 0
    # 老消息不再让整段失配：不裁剪时会返回 0（整段重发）
    assert known_prefix_length(
        [{"role": "user", "content": "b"}, {"role": "assistant", "content": "b 的回复"}], known
    ) == 2
    # 会话里比窗口多出的消息不能把窗口坐标顶大：known 头部多 2 条上下文块，窗口照常是从 0 起
    padded = [
        dict_signature({"role": "user", "content": "尾部上下文1"}),
        dict_signature({"role": "user", "content": "尾部上下文2"}),
        *known,
    ]
    assert known_prefix_length(window, padded) == 3
    full_window = [{"role": "user", "content": "b"}, {"role": "assistant", "content": "b 的回复"}]
    assert known_prefix_length(full_window, padded) == 2


# ── 超过回放上限 → 主动裁剪（一次性裁到 70%） ──────────────────────


async def _session_runs(store: AgnoSessionStore, session_id: str) -> list:
    """会话当前存的所有 run（按存储顺序，最旧在前）。"""
    from agno.db.base import SessionType

    session = await store.db.get_session(
        session_id=session_id, session_type=SessionType.AGENT, runs_limit=None
    )
    return list(getattr(session, "runs", None) or ())


def _live_message_count(runs: list) -> int:
    """非 history 消息条数（与 Agno ``get_messages`` 的回放口径一致）。"""
    return sum(
        1
        for run in runs
        for message in (getattr(run, "messages", None) or ())
        if not getattr(message, "from_history", False)
    )


async def _run_turns(store: AgnoSessionStore, session_id: str, texts: list[str]) -> None:
    provider = _Provider([])
    for text in texts:
        await run_agno_turn(
            provider=provider,
            messages=[{"role": "user", "content": text}],
            bridge=AgnoToolBridge(_Executor([])),
            max_tool_turns=1,
            session_id=session_id,
            session_store=store,
        )


async def test_trim_history_drops_oldest_runs_down_to_target(store):
    session_id = session_id_for("group-trim")
    await _run_turns(store, session_id, [f"第{i}条" for i in range(6)])
    before = await _session_runs(store, session_id)
    assert len(before) == 6
    assert _live_message_count(before) == 12  # 每轮 1 问 1 答

    # cap=5 → target = int(5 * 0.7) = 3：从最旧的 run 开始整 run 删
    removed = await store.trim_history(session_id, max_messages=5)

    after = await _session_runs(store, session_id)
    remaining = _live_message_count(after)
    assert removed > 0
    assert remaining <= 3 == max(1, int(5 * 0.7))
    assert len(after) < len(before)
    # 删的是最旧的：剩下的内容一定是最近那几轮
    kept = {run.run_id for run in after}
    assert kept == {run.run_id for run in before[len(before) - len(after):]}
    signatures = await store.history_signatures(session_id)
    assert "第0条" not in [signature[1] for signature in signatures]
    assert "第5条" in [signature[1] for signature in signatures]
    # 没超限就什么都不做
    assert await store.trim_history(session_id, max_messages=10_000) == 0


async def test_trim_history_removes_oldest_runs_until_under_target(store):
    """cap 很小（target=1）时也只会删到「剩余条数 <= target」为止，不会多删。"""
    session_id = session_id_for("group-trim-tiny")
    await _run_turns(store, session_id, ["一", "二", "三"])
    before = await _session_runs(store, session_id)
    assert _live_message_count(before) == 6

    removed = await store.trim_history(session_id, max_messages=1)

    after = await _session_runs(store, session_id)
    assert removed > 0
    assert _live_message_count(after) <= 1
    # 丢掉的是最旧的那些 run
    assert {run.run_id for run in after} <= {run.run_id for run in before}
    # 每条被删的 run 都参与计数：返回值就是「+ 被删掉的那些非 history 消息」
    assert removed == _live_message_count(before) - _live_message_count(after)


async def test_turn_after_trim_sees_only_kept_history(store):
    """裁剪后照常跑一轮：模型看到的历史从保留部分开始，被删的老消息不再出现。"""
    session_id = session_id_for("group-trim-turn")
    await _run_turns(store, session_id, [f"第{i}轮" for i in range(6)])
    await store.trim_history(session_id, max_messages=4)

    provider = _Provider([])
    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "裁剪后的新问题"}],
        bridge=AgnoToolBridge(_Executor([])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )

    seen = _contents(provider.calls[-1])
    assert seen[-1] == "裁剪后的新问题"
    assert seen.count("裁剪后的新问题") == 1
    assert "第0轮" not in seen
    # 保留下来的一轮仍在历史里
    assert "第5轮" in seen


async def test_known_prefix_after_trim_skips_the_deleted_head(store):
    """裁剪后窗口头部含被删消息时，仍能匹配到正确的边界（不整段重发）。"""
    session_id = session_id_for("group-trim-prefix")
    await _run_turns(store, session_id, [f"第{i}条" for i in range(6)])
    await store.trim_history(session_id, max_messages=4)

    signatures = await store.history_signatures(session_id)
    kept_texts = [signature[1] for signature in signatures]
    assert kept_texts  # 保留部分非空
    kept_user = next(text for text in kept_texts if text.startswith("第"))

    # 窗口：被裁掉的老消息 + 保留部分 + 新消息
    window = [
        {"role": "user", "content": "第0条"},  # 已被 trim 掉
        {"role": "user", "content": kept_user},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "全新的消息"},
    ]
    matched = await store.known_prefix(session_id, window)

    # 被裁掉的老消息被跳过、保留部分整段命中 → 边界是窗口坐标：命中到位置 2 → 3
    assert matched == 3
    # 老消息被跳过而不是让整段失配（修好之前这里是 0 → 整段重发）
    assert matched != 0
    # 水位线之后的窗口切片里只剩真正的新消息：没有把老消息又发一遍，也不会漏发/重发保留部分
    assert [m["content"] for m in window[matched:]] == ["全新的消息"]


# ── 匹配中断后的尾部锚定重新对齐 ────────────────────────────────────


def test_known_prefix_length_resyncs_when_known_tail_is_consumed():
    """非 tool 消息渲染不一致时：后面的消息能重新对齐并吃到 known 尾部，水位线必须推进。"""
    known = [
        dict_signature({"role": "user", "content": "问题"}),
        dict_signature({"role": "assistant", "content": "旧渲染的回答"}),
        dict_signature({"role": "user", "content": "补充说明"}),
        dict_signature({"role": "assistant", "content": "最终回答"}),
    ]
    window = [
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "压缩改写后的回答"},  # 指纹对不上
        {"role": "user", "content": "补充说明"},
        {"role": "assistant", "content": "最终回答"},
        {"role": "user", "content": "新的问题"},
    ]

    assert known_prefix_length(window, known) == 4
    assert [m["content"] for m in window[4:]] == ["新的问题"]


def test_known_prefix_length_rejects_resync_that_does_not_reach_known_tail():
    """新管线的独立窗口含相同样板块时不能盲目重新对齐（否则会吞掉真正的新消息）。

    窗口是一份全新的消息列表（历史由 Agno 回放），里面恰好复用了会话前文的固定提醒块；
    真正的新消息夹在中间。此时 known 尾部（旧激活的 assistant 输出）在窗口里找不到，
    说明这不是同一条时间线的延续 → 退回严格判据，新消息必须留在增量里。
    """
    known = [
        dict_signature({"role": "user", "content": "历史消息"}),
        dict_signature({"role": "user", "content": "固定提醒"}),
        dict_signature({"role": "user", "content": "时间块"}),
        dict_signature({"role": "assistant", "content": "上一轮回答"}),
        dict_signature({"role": "user", "content": "上一轮时间块"}),
        dict_signature({"role": "assistant", "content": "再上一轮回答"}),
    ]
    window = [
        {"role": "user", "content": "历史消息"},
        {"role": "user", "content": "跨轮新提醒"},  # 真正的新消息
        {"role": "user", "content": "固定提醒"},  # 与 known 前文相同的样板块
        {"role": "user", "content": "时间块"},
    ]

    # known 尾部没有在窗口里被消化 → 只认头部那一条，新提醒不能被吞掉
    assert known_prefix_length(window, known) == 1
    assert [m["content"] for m in window[1:3]] == ["跨轮新提醒", "固定提醒"]


def test_known_prefix_length_rejects_resync_across_a_new_message_between_repeated_blocks():
    """重复样板块之间夹了真正的新消息：不能在重复块上重新对齐把新消息吞掉。"""
    known = [
        dict_signature({"role": "user", "content": "a"}),
        dict_signature({"role": "user", "content": "b"}),
        dict_signature({"role": "user", "content": "b"}),
    ]
    window = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "user", "content": "NEW"},  # 真正的新消息（例如本轮提醒）
        {"role": "user", "content": "b"},  # 重复样板块，恰好撞上 known 尾部
    ]

    # 窗口跳过了 1 条（NEW），known 跳过了 0 条 → 不是同一条消息的渲染差异，退回严格判据
    assert known_prefix_length(window, known) == 2
    assert [m["content"] for m in window[2:]] == ["NEW", "b"]


def test_invalid_request_error_detection():
    import httpx

    from neobot_app.reply.orchestrator_parts.agent_agno_turn import _is_invalid_request_error
    from neobot_chat.schema.exceptions import ProviderError

    request = httpx.Request("POST", "http://127.0.0.1:9983/v1/chat/completions")
    bad_request = httpx.Response(400, request=request, text="孜然中转站: Invalid request.")
    exc_400 = httpx.HTTPStatusError("400 Bad Request", request=request, response=bad_request)
    assert _is_invalid_request_error(exc_400)
    # ProviderError 包装过的 400 也要认出来
    wrapped = ProviderError("调用失败: invalid_request", original=exc_400)
    assert _is_invalid_request_error(wrapped)

    assert not _is_invalid_request_error(RuntimeError("boom"))
    server_error = httpx.HTTPStatusError(
        "502 Bad Gateway", request=request, response=httpx.Response(502, request=request)
    )
    assert not _is_invalid_request_error(server_error)
