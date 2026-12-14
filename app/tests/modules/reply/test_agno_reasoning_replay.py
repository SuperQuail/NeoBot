"""思考（reasoning / thinking）与工具历史在 Agno 路径上的「不丢 + 回放」。

守住的契约：

1. **键路径统一**：DeepSeek 的思考写在 ``extensions["deepseek"]["reasoning_content"]``，
   适配层按同一套键路径读出（此前读顶层键 → 恒为 None，思考在进 Agno 之前就丢了）；
2. **经 Agno session 两轮回放**：第一轮的思考写进 session，第二轮请求体里带回来；
3. **工具调用 / 工具结果照常回放**：带思考的一轮同样不丢 tool_calls 与 tool 结果；
4. **回放落点按 provider 能力走**：never / when_tools / always 三种能力各按各的落点，
   不认 reasoning 输入字段的 provider 绝不回放（否则 400）；
5. **排查开关**：``NEOBOT_REASONING_REPLAY=off`` 能全局关掉回放。
"""

from __future__ import annotations

import pytest

from neobot_chat.reasoning_replay import (
    REPLAY_ALWAYS,
    REPLAY_NEVER,
    REPLAY_WHEN_TOOLS,
    ENV_REASONING_REPLAY,
    extract_reasoning,
    provider_label,
    replay_policy_of,
    replay_switch,
    should_replay,
)
from neobot_app.reply.agno_adapter.model import AgnoNeoBotModel, to_agno_message
from neobot_app.reply.agno_adapter.session import AgnoSessionStore, session_id_for
from neobot_app.reply.agno_adapter.tools import AgnoToolBridge
from neobot_app.reply.agno_adapter.turn import (
    _agno_result_to_dict,
    collect_new_messages,
    run_agno_turn,
)
from agno.models.message import Message as AgnoMessage


class _Provider:
    """按脚本回答的假 provider；记录每次模型调用收到的完整入参。

    ``policy`` 就是 provider 的思考回放能力声明，同时决定键路径往哪儿写。
    """

    model = "reasoning-test"
    registered_key = ""

    def __init__(self, script: list[dict], *, policy: str = REPLAY_WHEN_TOOLS) -> None:
        self.script = list(script)
        self.calls: list[list[dict]] = []
        self.reasoning_replay_policy = policy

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


def _deepseek_reply(text: str, reasoning: str, *, tool_calls: list[dict] | None = None) -> dict:
    """DeepSeek 官方响应形态：思考在 extensions.deepseek 下。"""
    response: dict = {
        "role": "assistant",
        "content": text,
        "extensions": {"deepseek": {"reasoning_content": reasoning}},
    }
    if tool_calls:
        response["tool_calls"] = tool_calls
    return response


def _assistant_messages(request: list[dict]) -> list[dict]:
    return [message for message in request if message.get("role") == "assistant"]


async def _stored_messages(store: AgnoSessionStore, session_id: str) -> list[AgnoMessage]:
    """直接读 session 库里持久化的消息（验证「思考真的落盘了」）。"""
    from agno.db.base import SessionType

    session = await store.db.get_session(
        session_id=session_id, session_type=SessionType.AGENT, runs_limit=10
    )
    assert session is not None
    return list(session.get_messages())


@pytest.fixture()
def store(tmp_path):
    return AgnoSessionStore(path=tmp_path / "agno" / "sessions.db", enabled=True)


# ── 1. 键路径 ──────────────────────────────────────────────────────


def test_extract_reasoning_reads_deepseek_namespace_and_fallbacks():
    # DeepSeek 的唯一生产方（providers/deepseek_offical.py）写的就是这个嵌套键
    assert extract_reasoning({"deepseek": {"reasoning_content": "x"}}) == ("x", None)
    # 中立载体（Anthropic / OpenAI 兼容 / 编排器内部消息）
    assert extract_reasoning({"reasoning": {"text": "y"}}) == ("y", None)
    # 顶层兼容键（旧版本 / 第三方直接塞进来的形态）
    assert extract_reasoning({"reasoning_content": "z"}) == ("z", None)
    # Anthropic 的 thinking 命名空间
    assert extract_reasoning({"anthropic": {"thinking": "t"}}) == ("t", None)
    # redacted 单独归位
    assert extract_reasoning({"reasoning": {"redacted": "r"}}) == (None, "r")
    # 空值不算思考
    assert extract_reasoning(None) == (None, None)
    assert extract_reasoning({}) == (None, None)
    assert extract_reasoning({"deepseek": {"reasoning_content": ""}}) == (None, None)


def test_adapter_parses_deepseek_reasoning_into_agno_model_response():
    """断点 1 回归：DeepSeek 的嵌套思考必须进 Agno 的 reasoning_content。"""
    model = AgnoNeoBotModel(id="reasoning-test", name="reasoning-test", provider_adapter=None)

    response = model._parse_provider_response(
        _deepseek_reply("答案", "我先想了三步", )
    )

    assert response.reasoning_content == "我先想了三步"
    assert response.content == "答案"


def test_agno_result_to_dict_keeps_reasoning_in_internal_carrier():
    """断点 2 回归：编排器消息里要带回思考，但绝不写顶层 reasoning_content 键。"""
    message = AgnoMessage(
        role="assistant",
        content="答案",
        reasoning_content="思考正文",
        redacted_reasoning_content="加密段",
    )

    converted = _agno_result_to_dict(message)

    assert converted["content"] == "答案"
    # 顶层键会让 OpenAI 兼容端点直接 400
    assert "reasoning_content" not in converted
    assert converted["extensions"]["reasoning"]["text"] == "思考正文"
    assert converted["extensions"]["reasoning"]["redacted"] == "加密段"
    # 没有思考的消息不带空壳 extensions
    assert "extensions" not in _agno_result_to_dict(AgnoMessage(role="assistant", content="hi"))


def test_to_agno_message_maps_reasoning_back_for_resend():
    """编排器 dict → Agno：没有 session 时每轮全量重发也不能丢思考。"""
    agno = to_agno_message(
        {"role": "assistant", "content": "答案", "extensions": {"reasoning": {"text": "想过了"}}}
    )

    assert agno.reasoning_content == "想过了"


# ── 2. 经 Agno session 两轮回放 ────────────────────────────────────


async def test_reasoning_survives_two_turns_through_agno_session(store):
    provider = _Provider(
        [
            _deepseek_reply("第一轮回答", "第一轮的思考"),
            {"role": "assistant", "content": "第二轮回答"},
        ],
        policy=REPLAY_WHEN_TOOLS,
    )
    session_id = session_id_for("group-reasoning")
    executor = _Executor(["probe_tool"])

    first = await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "第一轮提问"}],
        bridge=AgnoToolBridge(executor),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )
    # 第一轮：Api 里没有历史可回放，思考只在响应里
    assert all("extensions" not in message for message in provider.calls[0])
    # 产出里已经带回思考
    assert collect_new_messages(first)[0]["extensions"]["reasoning"]["text"] == "第一轮的思考"

    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "第二轮提问"}],
        bridge=AgnoToolBridge(executor),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )

    # 第二轮：历史 assistant 消息带着思考回来了（DeepSeek 带 tools 时必须回传）
    history_assistant = _assistant_messages(provider.calls[1])[0]
    assert history_assistant["content"] == "第一轮回答"
    text, _ = extract_reasoning(history_assistant.get("extensions"))
    assert text == "第一轮的思考"
    # session（SQLite）里也确实落下了思考：Agno 的 Message.to_dict 会写 reasoning_content
    stored = await _stored_messages(store, session_id)
    assert any(getattr(message, "reasoning_content", None) == "第一轮的思考" for message in stored)


async def test_reasoning_and_tool_history_are_replayed_together(store):
    """工具调用记录 + 工具结果 + 思考：下一轮请求体里三样都要在。"""
    provider = _Provider(
        [
            _deepseek_reply(
                "",
                "先查一下",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "probe_tool", "arguments": "{}"},
                    }
                ],
            ),
            {"role": "assistant", "content": "查完了"},
        ],
        policy=REPLAY_WHEN_TOOLS,
    )
    session_id = session_id_for("group-tool-reasoning")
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
    assert [m["role"] for m in produced] == ["assistant", "tool"]
    assert produced[0]["extensions"]["reasoning"]["text"] == "先查一下"

    await run_agno_turn(
        provider=provider,
        messages=[{"role": "user", "content": "接着来"}],
        bridge=AgnoToolBridge(_Executor(["probe_tool"])),
        max_tool_turns=1,
        session_id=session_id,
        session_store=store,
    )

    replay = provider.calls[1]
    assistant = _assistant_messages(replay)[0]
    # 工具调用记录回放
    assert assistant["tool_calls"][0]["function"]["name"] == "probe_tool"
    # 思考回放
    assert extract_reasoning(assistant.get("extensions"))[0] == "先查一下"
    # 工具结果回放
    tool_messages = [m for m in replay if m.get("role") == "tool"]
    assert tool_messages and tool_messages[0]["tool_call_id"] == "call-1"
    assert "probe_tool-result" in tool_messages[0]["content"]


# ── 3. 回放落点按 provider 能力走 ──────────────────────────────────


def _to_messages(provider, *, agno_messages, has_tools):
    model = AgnoNeoBotModel(
        id="reasoning-test", name="reasoning-test", provider_adapter=provider
    )
    return model._to_neobot_messages(agno_messages, has_tools=has_tools)


def _history_with_reasoning() -> list[AgnoMessage]:
    return [
        AgnoMessage(role="user", content="问"),
        AgnoMessage(role="assistant", content="答", reasoning_content="我想想"),
    ]


def test_never_provider_does_not_replay_reasoning():
    provider = _Provider([], policy=REPLAY_NEVER)

    request = _to_messages(provider, agno_messages=_history_with_reasoning(), has_tools=True)

    # OpenAI 系不认 reasoning 输入字段：无论有没有 tools 都不回放
    assert "extensions" not in request[1]
    assert replay_policy_of(provider) == REPLAY_NEVER


def test_when_tools_provider_replays_only_with_tools():
    provider = _Provider([], policy=REPLAY_WHEN_TOOLS)

    without_tools = _to_messages(provider, agno_messages=_history_with_reasoning(), has_tools=False)
    with_tools = _to_messages(provider, agno_messages=_history_with_reasoning(), has_tools=True)

    assert "extensions" not in without_tools[1]
    assert extract_reasoning(with_tools[1].get("extensions"))[0] == "我想想"
    # 载体里的 provider 字段来自 provider 的能力标签
    assert with_tools[1]["extensions"]["reasoning"]["provider"] == provider_label(provider)


def test_always_provider_replays_without_tools():
    provider = _Provider([], policy=REPLAY_ALWAYS)

    request = _to_messages(provider, agno_messages=_history_with_reasoning(), has_tools=False)

    assert extract_reasoning(request[1].get("extensions"))[0] == "我想想"


def test_replay_switch_turns_replay_off(monkeypatch):
    provider = _Provider([], policy=REPLAY_ALWAYS)
    monkeypatch.setenv(ENV_REASONING_REPLAY, "off")

    assert replay_switch() is False
    assert should_replay(provider, has_tools=True) is False
    request = _to_messages(provider, agno_messages=_history_with_reasoning(), has_tools=True)
    assert "extensions" not in request[1]


def test_replay_switch_widens_when_tools_but_never_for_never_providers(monkeypatch):
    monkeypatch.setenv(ENV_REASONING_REPLAY, "on")

    when_tools = _Provider([], policy=REPLAY_WHEN_TOOLS)
    never = _Provider([], policy=REPLAY_NEVER)

    assert should_replay(when_tools, has_tools=False) is True
    # 排查开关不是「乱塞字段」的开关：不认这个字段的端点照样不发
    assert should_replay(never, has_tools=True) is False
    assert replay_switch() is True


def test_unknown_provider_capability_defaults_to_never():
    class _Bare:
        model = "x"

    assert replay_policy_of(_Bare()) == REPLAY_NEVER
    assert should_replay(_Bare(), has_tools=True) is False


# ── 4. 端到端：适配层回放的思考真的落进了 DeepSeek 请求体 ──────────


def test_replayed_reasoning_lands_in_deepseek_request_body():
    from neobot_chat.providers.deepseek_offical import DeepSeekOfficalProvider

    provider = DeepSeekOfficalProvider(api_key="k", model="deepseek-reasoner")
    model = AgnoNeoBotModel(id="reasoning-test", name="reasoning-test", provider_adapter=provider)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "probe_tool",
                "description": "probe",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    request = model._to_neobot_messages(_history_with_reasoning(), has_tools=True)
    payload = provider._build_payload(request, tools, stream=False)

    # 断点 3 回归：DeepSeek 带 tools 时历史 reasoning_content 必须真的发出去
    assert payload["messages"][1]["reasoning_content"] == "我想想"

