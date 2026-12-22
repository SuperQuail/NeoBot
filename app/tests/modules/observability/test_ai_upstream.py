"""AI 上游异常判定：上游/网络故障降级，本地缺陷不降级。"""

from __future__ import annotations

import httpx

from neobot_app.utils.ai_upstream import is_ai_upstream_error, is_ai_upstream_error_text


class _ModelProviderError(Exception):
    """模拟 agno.ModelProviderError（类名匹配）。"""


def test_http_status_error_is_upstream() -> None:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    response = httpx.Response(429, text="rate limit exceeded", request=request)
    exc = httpx.HTTPStatusError("429 Too Many Requests", request=request, response=response)

    assert is_ai_upstream_error(exc)


def test_transport_error_is_upstream() -> None:
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    exc = httpx.ConnectError("connection refused", request=request)

    assert is_ai_upstream_error(exc)


def test_timeout_and_connection_error_are_upstream() -> None:
    assert is_ai_upstream_error(TimeoutError("model call timed out"))
    assert is_ai_upstream_error(ConnectionError("connection reset by peer"))


def test_wrapped_provider_error_is_upstream() -> None:
    cause = httpx.ReadTimeout("read timed out")
    wrapped = _ModelProviderError("upstream failed")
    wrapped.__cause__ = cause

    assert is_ai_upstream_error(wrapped)


def test_provider_error_without_cause_is_upstream() -> None:
    assert is_ai_upstream_error(_ModelProviderError("upstream failed"))


def test_provider_error_wrapping_local_defect_is_not_upstream() -> None:
    class _ProviderError(Exception):
        def __init__(self, message: str, original: BaseException | None = None) -> None:
            super().__init__(message)
            self.original = original

    wrapped = _ProviderError("ValueError: prompt 不能为空", ValueError("prompt 不能为空"))

    assert not is_ai_upstream_error(wrapped)


def test_exception_group_matches_nested_evidence() -> None:
    upstream = ExceptionGroup(
        "calls failed", [ValueError("local"), httpx.ConnectError("connection refused")]
    )
    local = ExceptionGroup("calls failed", [ValueError("local"), KeyError("config")])

    assert is_ai_upstream_error(upstream)
    assert not is_ai_upstream_error(local)


def test_error_with_upstream_status_attribute_is_upstream() -> None:
    class _ProviderResponseError(Exception):
        status_code = 402

    assert is_ai_upstream_error(_ProviderResponseError("payment required"))


def test_image_generation_error_info_status_is_upstream() -> None:
    class _ImageGenerationError(Exception):
        error_info = {"error_type": "HTTPStatusError", "status_code": 503}

    assert is_ai_upstream_error(_ImageGenerationError("upstream unavailable"))


def test_upstream_error_text_markers() -> None:
    assert is_ai_upstream_error_text("AI response timed out after 37s")
    assert is_ai_upstream_error_text("HTTPStatusError: Client error '401 Unauthorized' for url 'x'")
    assert is_ai_upstream_error_text("Insufficient Balance")
    assert is_ai_upstream_error_text("账户余额不足，请充值")
    assert is_ai_upstream_error_text("模型返回空输出：本轮没有正文也没有工具调用")


def test_local_failures_are_not_upstream() -> None:
    assert not is_ai_upstream_error(None)
    assert not is_ai_upstream_error(RuntimeError("未配置 chat provider，无法生成回复"))
    assert not is_ai_upstream_error(ValueError("prompt 不能为空"))
    assert not is_ai_upstream_error(ValueError("follow-up failed"))
    assert not is_ai_upstream_error_text("内部状态异常")
    assert not is_ai_upstream_error_text("非法状态转换: PENDING -> GENERATING")
