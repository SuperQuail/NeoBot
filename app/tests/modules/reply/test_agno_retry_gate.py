"""AgnoNeoBotModel 的重试门禁：发过消息之后 5xx/429 不再转成可重试异常。"""

from __future__ import annotations

import pytest
from agno.exceptions import ModelProviderError

from neobot_app.reply.agno_adapter.model import AgnoNeoBotModel


class _StatusError(RuntimeError):
    def __init__(self, status_code: int, message: str = "upstream failed") -> None:
        super().__init__(message)
        self.status_code = status_code


class _FailingProvider:
    model = "gpt-test"

    def __init__(self, status_code: int) -> None:
        self._status_code = status_code
        self.calls = 0

    async def chat(self, messages, tools=None):
        self.calls += 1
        raise _StatusError(self._status_code)


def _model(provider: _FailingProvider) -> AgnoNeoBotModel:
    return AgnoNeoBotModel(id="gpt-test", name="gpt-test", provider_adapter=provider)


async def test_502_is_retryable_before_any_send():
    """没发过消息时，502 仍按既有分类转成可重试的 ModelProviderError。"""
    model = _model(_FailingProvider(502))

    with pytest.raises(ModelProviderError) as excinfo:
        await model.ainvoke([])

    assert excinfo.value.status_code == 502
    assert isinstance(model.last_error, _StatusError)


async def test_502_is_not_retried_after_send_reply():
    """执行过 send_reply 之后，502 原样上抛：重试会把同一条回复再发一遍。"""
    model = _model(_FailingProvider(502))
    model.sent_tool_called = True

    with pytest.raises(_StatusError) as excinfo:
        await model.ainvoke([])

    # 原样上抛，不包装成 Agno 的可重试异常
    assert not isinstance(excinfo.value, ModelProviderError)
    assert excinfo.value.status_code == 502


async def test_429_is_not_retried_after_send_reply():
    model = _model(_FailingProvider(429))
    model.sent_tool_called = True

    with pytest.raises(_StatusError):
        await model.ainvoke([])


async def test_sent_tool_flag_defaults_to_false():
    """标记默认关闭：本轮开头不得自带「已发送」状态。"""
    model = _model(_FailingProvider(500))

    assert model.sent_tool_called is False


async def test_bridge_send_tool_disables_retry_for_next_model_call():
    """真正接线：桥执行过发送工具后，下一次模型调用的 5xx 不再可重试。"""
    from neobot_app.reply.agno_adapter.tools import AgnoToolBridge

    class _Executor:
        def definitions(self):
            return [
                {
                    "type": "function",
                    "function": {"name": "send_reply", "parameters": {"type": "object"}},
                }
            ]

        async def execute(self, name, args):
            return "sent"

    bridge = AgnoToolBridge(_Executor())
    await bridge.invoke("send_reply", {"text": "hi"})
    model = _model(_FailingProvider(502))
    model.tool_bridge = bridge

    with pytest.raises(_StatusError):
        await model.ainvoke([])
