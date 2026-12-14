"""历史归属契约：对话历史归 Agno session，NeoBot 每轮只喂增量。

守住四件事：

1. ``build_agno_agent`` 的会话契约（有 db 才持有历史，且没有 db 时四项全关）；
2. 同一 session 的第二轮请求上下文包含第一轮（由 Agno 历史提供）；
3. 本轮新增消息不会被重复注入（增量只发一次）；
4. 不同会话键不串历史，工具结果在下一轮可见。
"""

from __future__ import annotations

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
