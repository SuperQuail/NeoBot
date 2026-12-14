"""magpie 作为供应商时，NeoBot 不再自己记计费与缓存。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from neobot_app.reply.orchestrator_parts.agent_agno_turn import (
    AgentAgnoTurnMixin,
    is_magpie_provider,
)


# ── 判定函数 ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "provider",
    [
        SimpleNamespace(base_url="http://127.0.0.1:9983/v1", registered_key="auto/gpt-5"),
        SimpleNamespace(registered_key="magpie"),
        SimpleNamespace(registered_key="MAGPIE "),
        SimpleNamespace(platform="magpie"),
        SimpleNamespace(provider_name="Magpie"),
        # 包装器：真正发请求的是内层
        SimpleNamespace(registered_key="main_agent", _primary=SimpleNamespace(base_url="http://127.0.0.1:9983/v1")),
    ],
)
def test_is_magpie_provider_matches(provider):
    assert is_magpie_provider(provider) is True


@pytest.mark.parametrize(
    "provider",
    [
        None,
        SimpleNamespace(base_url="https://api.openai.com/v1", registered_key="main_agent"),
        SimpleNamespace(base_url="http://127.0.0.1:9984/v1"),
        SimpleNamespace(registered_key="", platform="deepseek"),
        SimpleNamespace(registered_key="main_agent", _primary=SimpleNamespace(base_url="https://api.deepseek.com")),
    ],
)
def test_is_magpie_provider_rejects_others(provider):
    assert is_magpie_provider(provider) is False


# ── 一轮 turn 的记录行为 ────────────────────────────────────────


class _Recorder(AgentAgnoTurnMixin):
    """只保留本用例关心的方法：记录调用统计。"""

    def __init__(self, provider):
        self._provider = provider
        self._balance_checker = None
        self._cost_pipeline_enabled = lambda: True
        self._cache_calculator = object()
        self._provider_cache_key = lambda: "gpt-test"
        self.usage_calls: list[dict] = []
        self.cache_calls: list[dict] = []
        self.debug_calls: list[tuple[str, dict]] = []
        self.context_calls: list[dict] = []

    def _get_model_response_timeout_seconds(self, event):
        return 5.0

    async def _record_context(self, event, messages, *, iteration, stage, response=None):
        self.context_calls.append({"iteration": iteration, "stage": stage})

    def _record_cache_request(self, messages, response):
        self.cache_calls.append({"messages": messages})

    def _record_debug(self, stage, event, **extra):
        self.debug_calls.append((stage, extra))


@pytest.fixture()
def turn(monkeypatch):
    """跑一次真实的 Agno turn，只替换 provider 与记录器。"""

    async def _run(provider, usage=None):
        from neobot_app.reply.agno_adapter.turn import run_agno_turn

        recorder = _Recorder(provider)
        recorded: list[dict] = []

        class _UsageTracker:
            async def record(self, **kwargs):
                recorded.append(kwargs)

        monkeypatch.setattr(
            "neobot_app.statistics.tracker.get_usage_tracker", lambda: _UsageTracker()
        )

        class _Bridge:
            def toolkit(self, name="t"):
                return None

            called_tools: list[str] = []
            current_call_id = ""
            execution_lock = None

            def definitions(self):
                return []

            def sync_toolkit(self, toolkit):
                return None

            def refresh(self):
                return False

        async def _fake_run_agno_turn(**kwargs):
            observer = kwargs.get("response_observer")
            if observer is not None:
                await observer(
                    [{"role": "user", "content": "hi"}],
                    {"role": "assistant", "content": "hi"},
                )
            return SimpleNamespace(
                usage=usage,
                raw_response={"content": "hi"},
                model_calls=1,
                tool_names=[],
                tool_failures=0,
                messages=[],
                image_parts=[],
                cancelled=False,
            )

        monkeypatch.setattr("neobot_app.reply.agno_adapter.run_agno_turn", _fake_run_agno_turn)
        assert run_agno_turn is not None

        async def _noop_emit(*args, **kwargs):
            return SimpleNamespace(payload={}, consumed=False, result=None)

        recorder._emit_runtime_event = _noop_emit
        recorder._append_block = lambda *a, **k: None
        recorder._logger = SimpleNamespace(debug=lambda *a, **k: None, warning=lambda *a, **k: None)

        class _Executor:
            def is_tool_authorized(self, name):
                return True

        recorder._agno_tool_bridge = lambda **kwargs: _Bridge()
        event = SimpleNamespace(event_id=1, conversation_ref=None, state=None, error=None)
        state = SimpleNamespace(cancelled=False)

        outcome, _vision, _names, _raw = await AgentAgnoTurnMixin._run_agno_agent_turn(
            recorder,
            event=event,
            queue=None,
            queue_copy=None,
            queue_key="k",
            iteration=0,
            messages=[],
            request_messages=[],
            reply_toolset=SimpleNamespace(executor=_Executor()),
            vision_context=SimpleNamespace(manual_parts=[]),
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
        return recorder, recorded, outcome

    return _run


async def test_magpie_skips_usage_and_cache_records(turn):
    provider = SimpleNamespace(
        model="auto/gpt-5", registered_key="magpie", base_url="http://127.0.0.1:9983/v1"
    )
    recorder, recorded, outcome = await turn(provider, usage={"input_tokens": 1, "output_tokens": 2})

    assert outcome == "continue"
    assert recorded == []
    assert recorder.cache_calls == []
    # 观测字段保留，并打上 magpie 标记
    stages = [stage for stage, _ in recorder.debug_calls]
    assert "agent_iteration" in stages
    iteration = dict(recorder.debug_calls[stages.index("agent_iteration")][1])
    assert iteration["billing"] == "magpie"
    assert iteration["engine"] == "agno"


async def test_non_magpie_still_records_usage_and_cache(turn):
    provider = SimpleNamespace(
        model="gpt-4o", registered_key="main_agent", base_url="https://api.openai.com/v1"
    )
    recorder, recorded, outcome = await turn(provider, usage={"input_tokens": 1, "output_tokens": 2})

    assert outcome == "continue"
    assert len(recorded) == 1
    assert recorded[0]["registered_key"] == "main_agent"
    assert len(recorder.cache_calls) == 1
    stages = [stage for stage, _ in recorder.debug_calls]
    assert "billing" not in dict(recorder.debug_calls[stages.index("agent_iteration")][1])
