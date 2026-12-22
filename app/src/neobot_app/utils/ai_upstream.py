"""AI 上游异常判定：用于把模型/供应商侧故障从 ERROR 降级为 WARNING。

网络波动、超时、限流、余额不足/欠费、鉴权失败、上游 4xx/5xx、上游回包解析失败
都属于可重试的外部依赖故障：按 WARNING 记录即可，不应触发自修复。本地程序缺陷
（未配置 provider、参数非法、内部状态异常等）仍按 ERROR 记录。

异常可能被多层包装（ProviderError -> httpx.HTTPStatusError、agno 的
ModelProviderError -> 原始异常等），这里沿 ``original`` / ``__cause__`` /
``__context__`` / ExceptionGroup 逐层检查类型、HTTP 状态码与错误文本。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import httpx

#: 异常类名（按 MRO 检查）里出现这些片段即视为上游异常。
_TYPE_MARKERS = (
    "providererror",  # neobot_chat.ProviderError / agno.ModelProviderError
    "httperror",
    "httpstatuserror",
    "timeout",  # httpx.TimeoutException / APITimeoutError / 自定义 *Timeout*
    "transporterror",
    "connecterror",
    "networkerror",
    "remoteprotocolerror",
    "readerror",
    "writeerror",
    "ratelimit",
    "apiconnection",
    "apistatus",
    "authenticationerror",
    "permissiondenied",
    "badrequesterror",
    "notfounderror",
    "unprocessableentity",
    "internalservererror",
    "serviceunavailable",
    "overloadederror",
    "imagegenerationerror",
)

#: 通用包装器片段：ProviderError 也可能包住本地缺陷，有因果链时交给链上具体异常判定。
_WRAPPER_TYPE_MARKERS = ("providererror",)

#: 异常文本（或事件里保存的错误字符串）出现这些片段即视为上游异常。
_TEXT_MARKERS = (
    "providererror",
    "modelprovidererror",
    "nativevisionunsupported",
    "httpstatuserror",
    "api error",
    "模型接口返回错误响应",
    "生图接口返回错误状态码",
    "生图接口返回数据解析失败",
    # 余额 / 配额 / 鉴权 / 限流
    "insufficient balance",
    "insufficient_quota",
    "insufficient quota",
    "exceeded your current quota",
    "余额不足",
    "欠费",
    "payment required",
    "rate limit",
    "too many requests",
    "限流",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "unauthorized",
    "authentication error",
    "permission denied",
    "model_not_found",
    "invalid_request_error",
    "context_length_exceeded",
    "maximum context length",
    # 网络波动 / 超时
    "timed out",
    "timeouterror",
    "readtimeout",
    "connecttimeout",
    "writetimeout",
    "pooltimeout",
    "调用超时",
    "请求超时",
    "响应超时",
    "connection error",
    "connection reset",
    "connection refused",
    "connection aborted",
    "connecterror",
    "server disconnected",
    "remote protocol error",
    "network error",
    "网络波动",
    "网络异常",
    "网络错误",
    "temporary failure",
    "name or service not known",
    "getaddrinfo",
    # 上游网关 / 上游返回异常
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "internal server error",
    "overloaded",
    "upstream error",
    "上游异常",
    "上游服务",
    "上游接口",
    "模型返回空输出",
    "模型输出被输出上限截断",
)

_STATUS_TEXT_RE = re.compile(
    r"(?:"
    r"\b(?:status(?:_code)?|http|错误码|状态码)\s*[:=]?\s*"
    r"|\b(?:client|server)\s+error\s+'"
    r"|\bHTTP(?:/\d(?:\.\d)?)?\s+"
    r")([45]\d{2})\b",
    re.IGNORECASE,
)

_STATUS_ATTRS = ("status_code", "http_status")


def _as_upstream_status(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        code = value
    elif isinstance(value, str) and value.strip().isdigit():
        code = int(value.strip())
    else:
        return None
    return code if 400 <= code <= 599 else None


def _exception_status(exc: BaseException) -> int | None:
    for attr in _STATUS_ATTRS:
        code = _as_upstream_status(getattr(exc, attr, None))
        if code is not None:
            return code
    response = getattr(exc, "response", None)
    if response is not None:
        code = _as_upstream_status(getattr(response, "status_code", None))
        if code is not None:
            return code
    info = getattr(exc, "error_info", None)
    if isinstance(info, dict):
        code = _as_upstream_status(info.get("status_code"))
        if code is not None:
            return code
    return None


def _nested_exceptions(exc: BaseException) -> list[BaseException]:
    nested: list[BaseException] = []
    for attr in ("original", "__cause__", "__context__"):
        child = getattr(exc, attr, None)
        if isinstance(child, BaseException):
            nested.append(child)
    group = getattr(exc, "exceptions", None)
    if isinstance(group, (list, tuple)):
        nested.extend(item for item in group if isinstance(item, BaseException))
    return nested


def _type_looks_upstream(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, httpx.HTTPError)):
        return True
    markers = {
        marker
        for cls in type(exc).__mro__
        for marker in _TYPE_MARKERS
        if marker in cls.__name__.casefold()
    }
    if not markers:
        return False
    # ProviderError / ModelProviderError 是通用包装器：带因果链时交给链上的
    # 具体异常判定，避免把包在里面的本地 ValueError / KeyError 误判为上游。
    if markers <= set(_WRAPPER_TYPE_MARKERS) and _nested_exceptions(exc):
        return False
    return True


def _text_looks_upstream(text: str) -> bool:
    if not text:
        return False
    if _STATUS_TEXT_RE.search(text):
        return True
    lowered = text.casefold()
    return any(marker in lowered for marker in _TEXT_MARKERS)


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        stack.extend(_nested_exceptions(current))


def is_ai_upstream_error_text(text: str | None) -> bool:
    """错误字符串是否来自 AI 上游（用于只有事件错误文本、没有异常对象的场合）。"""
    return _text_looks_upstream(str(text or ""))


def is_ai_upstream_error(exc: BaseException | None) -> bool:
    """异常及其因果链是否来自 AI 上游（网络 / 超时 / 限流 / 欠费 / 上游响应错误）。"""
    if exc is None:
        return False
    for current in _iter_exception_chain(exc):
        if _type_looks_upstream(current):
            return True
        if _exception_status(current) is not None:
            return True
        try:
            text = str(current)
        except Exception:
            text = ""
        if _text_looks_upstream(text):
            return True
    return False


__all__ = ["is_ai_upstream_error", "is_ai_upstream_error_text"]
