"""模型上下文窗口阈值策略：80% 总结 → >60% 丢弃 reasoning → >60% 完整总结。"""

from __future__ import annotations

from types import SimpleNamespace

from neobot_app.message.queue import MessageQueue, SelfSentToolCall
from neobot_app.reply.orchestrator_parts.agent_prompt import AgentPromptMixin
from neobot_app.reply.orchestrator_parts.generate import GenerateMixin
from neobot_app.runtime.context_limit import (
    CONTEXT_REASONING_DROP_RATIO,
    CONTEXT_SUMMARY_TRIGGER_RATIO,
    context_usage_ratio,
    estimate_messages_tokens,
    resolve_context_window,
    should_auto_summarize,
    should_drop_reasoning,
    strip_reasoning_blocks,
    strip_reasoning_from_queue,
)
from neobot_contracts.ports.logging import NullLogger


class _Provider:
    def __init__(self, responses: list[str], *, context_window: int = 0) -> None:
        self._responses = list(responses)
        self.context_window = context_window
        self.calls: list[list[dict]] = []

    async def chat(self, messages, tools=None):
        self.calls.append(list(messages))
        content = self._responses.pop(0) if self._responses else ""
        return {"role": "assistant", "content": content}


class _Stub(AgentPromptMixin, GenerateMixin):
    def __init__(self, provider=None) -> None:
        self._provider = provider
        self._logger = NullLogger()
        self._closed = False
        self._config = None
        self._debug_events: list[str] = []

    def _record_debug(self, stage, event, **extra) -> None:
        self._debug_events.append(str(stage))


def test_ratio_thresholds_match_policy() -> None:
    assert should_auto_summarize(79, 100) is False
    assert should_auto_summarize(80, 100) is True
    assert should_drop_reasoning(60, 100) is False
    assert should_drop_reasoning(61, 100) is True
    assert context_usage_ratio(50, 100) == 0.5
    assert context_usage_ratio(50, 0) == 0.0
    assert CONTEXT_SUMMARY_TRIGGER_RATIO == 0.8
    assert CONTEXT_REASONING_DROP_RATIO == 0.6


def test_resolve_context_window_prefers_provider_attr() -> None:
    provider = SimpleNamespace(context_window=128000, registered_key="missing")
    assert resolve_context_window(provider) == 128000
    assert resolve_context_window(SimpleNamespace(context_window="8000")) == 8000
    assert resolve_context_window(None) == 0


def test_strip_reasoning_blocks_removes_all_shapes() -> None:
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "回答"},
                {"type": "thinking", "thinking": "隐藏思考"},
            ],
            "reasoning_content": "顶层思考",
            "extensions": {
                "reasoning": {"text": "中立载体思考"},
                "anthropic": {"thinking_blocks": [{"type": "thinking"}]},
                "other": {"keep": True},
            },
        },
        {"role": "user", "content": "你好"},
    ]

    removed = strip_reasoning_blocks(messages)

    assert removed == 4
    assistant = messages[0]
    assert "reasoning_content" not in assistant
    assert assistant["extensions"] == {"other": {"keep": True}}
    assert assistant["content"] == [{"type": "text", "text": "回答"}]
    assert messages[1]["content"] == "你好"


def test_strip_reasoning_from_queue_clears_tool_records() -> None:
    queue = MessageQueue()
    queue.push_tool_call(
        "1",
        SelfSentToolCall(
            name="web_search",
            arguments={"q": "x"},
            result={"ok": True},
            reasoning="思考过",
            call_id="call-1",
        ),
    )
    assert strip_reasoning_from_queue(queue, "1") == 1
    entry = queue.entries("1")[0]
    assert entry.tool_call.reasoning == ""


async def test_context_limit_summarizes_at_80_percent() -> None:
    provider = _Provider(["## Summary\n- enough content to be a checkpoint"], context_window=7000)
    stub = _Stub(provider)
    messages = [{"role": "system", "content": "system"}]
    for index in range(30):
        messages.append(
            {
                "role": "user" if index % 2 == 0 else "assistant",
                "content": f"m{index} " + "x" * 120,
            }
        )
    action = await stub._apply_context_limit(
        SimpleNamespace(event_id="e1"), messages, stage="test"
    )
    assert action == "summarized"
    assert len(provider.calls) == 1
    assert any("<compacted-summary>" in str(m.get("content") or "") for m in messages)


async def test_context_limit_drops_reasoning_when_still_over_60_percent() -> None:
    provider = _Provider(
        ["## Summary\n- compact checkpoint text long enough"], context_window=0
    )
    stub = _Stub(provider)
    messages = [{"role": "system", "content": "system"}]
    for index in range(4):
        messages.append({"role": "user", "content": f"old-{index} " + "a" * 60})
    for index in range(8):
        messages.append(
            {
                "role": "assistant",
                "content": f"recent-{index}",
                "extensions": {"reasoning": {"text": "r" * 1000}},
            }
        )
    initial = estimate_messages_tokens(messages)
    provider.context_window = int(initial / 0.85)
    assert should_auto_summarize(initial, provider.context_window)

    queue = MessageQueue()
    queue.push_tool_call(
        "q",
        SelfSentToolCall(
            name="web_search", result={"ok": True}, reasoning="queue-think", call_id="c"
        ),
    )

    action = await stub._apply_context_limit(
        SimpleNamespace(event_id="e2"), messages, queue=queue, queue_key="q"
    )

    assert action == "reasoning_dropped"
    assert len(provider.calls) == 1
    assert all("reasoning" not in (m.get("extensions") or {}) for m in messages)
    assert queue.entries("q")[0].tool_call.reasoning == ""


async def test_warmup_over_threshold_triggers_summary_once(monkeypatch) -> None:
    provider = _Provider(
        ["## Summary\n- warmup compaction summary long enough"], context_window=6000
    )
    stub = _Stub(provider)
    role_messages = [
        {"role": "user", "content": f"m{i} " + "x" * 240} for i in range(20)
    ]
    monkeypatch.setattr(
        "neobot_app.prompt.role_messages.build_role_messages",
        lambda queue, queue_key: role_messages,
    )
    queue = MessageQueue()
    queue.push_tool_call(
        "u1", SelfSentToolCall(name="web_search", result={"ok": True}, call_id="c1")
    )

    action = await stub.apply_context_limit_after_warmup(queue, "u1", kind="private")

    assert action == "summarized"
    assert len(provider.calls) == 1
    record = stub._history_summary_store().load("u1")
    assert record is not None
    assert "warmup compaction summary" in record.summary


async def test_context_limit_full_summary_without_original_context() -> None:
    provider = _Provider(
        [
            "## Summary\n- first compaction checkpoint text is here",
            "## Summary\n- full final summary text is here and long enough",
        ],
        context_window=0,
    )
    stub = _Stub(provider)
    messages = [{"role": "system", "content": "system"}]
    for index in range(4):
        messages.append({"role": "user", "content": f"old-{index} " + "a" * 60})
    for index in range(8):
        messages.append({"role": "assistant", "content": f"recent-{index} " + "y" * 900})
    initial = estimate_messages_tokens(messages)
    provider.context_window = int(initial / 0.85)

    action = await stub._apply_context_limit(
        SimpleNamespace(event_id="e3"), messages
    )

    assert action == "full_summary"
    assert len(provider.calls) == 2
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert "<compacted-summary>" in messages[1]["content"]
    assert "recent-0" not in messages[1]["content"]
