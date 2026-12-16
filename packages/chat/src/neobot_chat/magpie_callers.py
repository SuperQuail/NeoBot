"""Magpie 调用方切分：按当前模块把 ``magpie-neobot`` 标记扩展为 ``magpie-neobot-<module>``。

Magpie 网关识别 ``Bearer magpie-<app>`` 形式的调用方标记并按名称分组统计；
在不依赖 ``caller-keys.json`` 的情况下，只要把标记换成
``magpie-neobot-<caller>``，Usage 就会记成对应的 ``neobot-<caller>``。
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

MAGPIE_GATEWAY_MARKER = "magpie-neobot"
_CALLER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")

_current_caller: ContextVar[str | None] = ContextVar("neobot_magpie_caller", default=None)


def current_magpie_caller() -> str | None:
    return _current_caller.get()


def normalize_magpie_caller(name: object) -> str | None:
    text = str(name or "").strip().lower()
    if not text:
        return None
    return text if _CALLER_PATTERN.match(text) else None


@contextmanager
def magpie_caller(name: str | None) -> Iterator[None]:
    """在当前异步上下文内指定 Magpie 调用方模块名（无效名称忽略）。"""
    normalized = normalize_magpie_caller(name)
    token = _current_caller.set(normalized)
    try:
        yield
    finally:
        _current_caller.reset(token)


def apply_magpie_caller(api_key: str) -> str:
    """把基础网关标记按当前模块扩展；非基础标记/真实密钥原样返回。"""
    text = str(api_key or "")
    caller = _current_caller.get()
    if not caller or text != MAGPIE_GATEWAY_MARKER:
        return text
    return f"{MAGPIE_GATEWAY_MARKER}-{caller}"


class MagpieCallerAuth(httpx.Auth):
    """按请求时的 ContextVar 改写 Authorization / x-api-key 中的 Magpie 标记。"""

    def __init__(self, api_key: str) -> None:
        self._api_key = str(api_key or "")

    def auth_flow(self, request: httpx.Request) -> Iterator[httpx.Request]:
        key = apply_magpie_caller(self._api_key)
        if key != self._api_key:
            if "authorization" in request.headers:
                request.headers["Authorization"] = f"Bearer {key}"
            if "x-api-key" in request.headers:
                request.headers["x-api-key"] = key
        yield request
