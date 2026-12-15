"""一轮 Agno turn 结束后，assistant 的思考（reason content）落进会话历史。

链路：模型响应里的思考 → 本轮新产出的 assistant 消息（``extensions.reasoning``）
→ ``_turn_reasoning`` 抽出来 → ``_attach_turn_reasoning`` 回填到本轮新入队的
工具调用 / 自身发言条目（``queue`` 与管线快照 ``queue_copy`` 都写）→ 管线重建后
``build_role_messages`` 能把它还原成 ``extensions.reasoning``，历史压缩的 transcript
也能读到它（见 ``test_queue_reasoning_history.py``）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from neobot_app.message.queue import MessageQueue, QueueEntryType, SelfSentToolCall
from neobot_app.reply.orchestrator_parts.agent_agno_turn import AgentAgnoTurnMixin

KEY = "42"
BOT_QQ = 10001
REASONING = "先确认一下用户问的是哪天的天气，再决定要不要调用搜索"


class _Recorder(AgentAgnoTurnMixin):
    """只保留本用例关心的方法：一轮 turn 的最小宿主。"""

    def __init__(self, provider) -> None:
        self._provider = provider
        self._balance_checker = None
        self._logger = SimpleNamespace(debug=lambda *a, **k: None, warning=lambda *a, **k: None)
        self.debug_calls: list[str] = []

    def _get_model_response_timeout_seconds(self, event):
        return 5.0

    async def _record_context(self, event, messages, *, iteration, stage, response=None):
        return None

    def _record_debug(self, stage, event, **extra):
        self.debug_calls.append(str(stage))


def _assistant(reasoning: str, *, tool_call_id: str = "call_1") -> SimpleNamespace:
    """Agno 侧的 assistant 消息（思考挂在 ``reasoning_content`` 上）。"""
    return SimpleNamespace(
        role="assistant",
        content="",
        reasoning_content=reasoning,
        redacted_reasoning_content=None,
        tool_calls=[
            {
                "id": tool_call_id,
                "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "天气"}'},
            }
        ],
        from_history=False,
    )


@pytest.fixture()
def run_turn(monkeypatch):
    """跑一次真实的 ``_run_agno_agent_turn``，只替换 Agno 与 provider。"""

    async def _run(*, queue: MessageQueue, queue_copy: MessageQueue, reasoning: str = REASONING):
        recorder = _Recorder(SimpleNamespace(native_vision=False, model="test", registered_key="test"))

        class _Bridge:
            called_tools = ["web_search"]
            current_call_id = "call_1"
            execution_lock = None
            fatal_error = None

            def toolkit(self, name="t"):
                return None

            def definitions(self):
                return []

            def sync_toolkit(self, toolkit):
                return None

            def refresh(self):
                return False

        async def _fake_run_agno_turn(**kwargs):
            # 工具在 run 期间执行并入队（真实路径里是 Agno → execute_reply_tool）
            record = SelfSentToolCall(
                name="web_search",
                arguments={"query": "天气"},
                result={"ok": True, "value": "晴"},
                ok=True,
                compact=True,
                call_id="call_1",
            )
            queue.push_tool_call(KEY, record)
            if queue_copy is not queue:
                queue_copy.push_tool_call(KEY, record)
            return SimpleNamespace(
                usage=None,
                raw_response={"content": "", "tool_calls": []},
                model_calls=1,
                tool_names=["web_search"],
                tool_failures=0,
                messages=[_assistant(reasoning)],
                sent_messages=[],
                image_parts=[],
                cancelled=False,
            )

        monkeypatch.setattr("neobot_app.reply.agno_adapter.run_agno_turn", _fake_run_agno_turn)

        async def _noop_emit(*args, **kwargs):
            return SimpleNamespace(payload={}, consumed=False, result=None)

        recorder._emit_runtime_event = _noop_emit
        recorder._append_block = lambda *a, **k: None
        recorder._agno_tool_bridge = lambda **kwargs: _Bridge()

        class _Executor:
            def is_tool_authorized(self, name):
                return True

        event = SimpleNamespace(event_id=1, conversation_ref=None, state=None, error=None)
        state = SimpleNamespace(cancelled=False)
        await AgentAgnoTurnMixin._run_agno_agent_turn(
            recorder,
            event=event,
            queue=queue,
            queue_copy=queue_copy,
            queue_key=KEY,
            iteration=0,
            messages=[],
            request_messages=[],
            reply_toolset=SimpleNamespace(executor=_Executor()),
            vision_context=SimpleNamespace(manual_parts=[], request_messages=lambda m: m),
            native_vision_active=False,
            state=state,
            tool_name_by_call_id={},
            tool_failure_streak={},
            max_iterations=1,
            remaining=None,
            silent_remaining=lambda *a, **k: 0,
            reset_silent_deadline=lambda *a, **k: None,
            cancel_for_silence=lambda *a, **k: None,
        )
        return recorder

    return _run


def _tool_entries(queue: MessageQueue) -> list:
    return [entry for entry in queue.entries(KEY) if entry.kind == QueueEntryType.TOOL_CALL]


async def test_turn_attaches_reasoning_to_new_tool_call_entries(run_turn) -> None:
    """本轮入队的工具调用拿到本轮思考；源队列与管线快照都写。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue_copy = queue.clone(KEY)

    await run_turn(queue=queue, queue_copy=queue_copy)

    assert _tool_entries(queue)[0].tool_call.reasoning == REASONING
    assert _tool_entries(queue_copy)[0].tool_call.reasoning == REASONING


async def test_turn_does_not_touch_reasoning_of_earlier_entries(run_turn) -> None:
    """上一轮的老条目保持自己的思考：新思考只写本轮新增的条目。"""
    queue = MessageQueue(bot_account=BOT_QQ)
    queue.push_tool_call(
        KEY,
        SelfSentToolCall(
            name="web_search",
            arguments={"query": "旧"},
            result={"ok": True},
            ok=True,
            call_id="call_old",
            reasoning="上一轮的思考",
        ),
    )

    await run_turn(queue=queue, queue_copy=queue.clone(KEY))

    by_call = {
        entry.tool_call.call_id: entry.tool_call.reasoning
        for entry in _tool_entries(queue)
    }
    assert by_call == {"call_old": "上一轮的思考", "call_1": REASONING}


async def test_turn_without_reasoning_leaves_entries_untouched(run_turn) -> None:
    """模型没给思考（非深度思考模型）：条目照常入队，思考保持空串。"""
    queue = MessageQueue(bot_account=BOT_QQ)

    await run_turn(queue=queue, queue_copy=queue.clone(KEY), reasoning="")

    assert _tool_entries(queue)[0].tool_call.reasoning == ""


async def test_turn_reasoning_reads_neutral_extensions_carrier() -> None:
    """思考以中立载体 ``extensions.reasoning`` 出现在消息上时同样取得到。

    先看本轮新产出的 assistant 消息，缺失时回退到原始响应；两处都没有就是空串。
    """
    result = SimpleNamespace(raw_response={"extensions": {"reasoning": {"text": REASONING}}})

    assert AgentAgnoTurnMixin._turn_reasoning([{"role": "user"}], result) == REASONING
    assert (
        AgentAgnoTurnMixin._turn_reasoning(
            [{"role": "assistant", "extensions": {"reasoning": {"text": "消息上的思考"}}}],
            result,
        )
        == "消息上的思考"
    )
    assert AgentAgnoTurnMixin._turn_reasoning([], SimpleNamespace(raw_response={})) == ""
