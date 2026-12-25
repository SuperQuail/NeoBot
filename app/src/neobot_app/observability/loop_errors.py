"""Windows Proactor 事件循环的良性连接重置噪声过滤。

对端 RST 之后，``ProactorEventLoop`` 清理半开连接时会在
``_ProactorBasePipeTransport._loop_writing`` / ``_call_connection_lost`` 回调里
抛出 ``ConnectionResetError [WinError 10054]``（以及 ``_force_close`` 取消写 future
后 ``assert f is self._write_fut`` 的竞态断言）。这类异常不经过任何业务帧、不影响
请求结果，但默认异常处理器会把它记成 asyncio ERROR 日志，自修复系统再把它计为
「未处理异常」——噪声就这样反复唤醒自修复任务。

这里只吞掉这几个回调里的连接重置类异常（并记一条 DEBUG），其余一律交回默认处理器。
"""

from __future__ import annotations

from typing import Any

import loguru

_MODULE = "app.asyncio"

#: 已知会抛出连接清理噪声的 Proactor 回调（bound method 的 ``__qualname__``）。
_BENIGN_CALLBACKS = frozenset(
    {
        "_ProactorBasePipeTransport._loop_writing",
        "_ProactorBasePipeTransport._call_connection_lost",
        "_ProactorBaseWritePipeTransport._loop_writing",
        "_ProactorDatagramTransport._loop_writing",
    }
)
#: 这些写回调里的 ``AssertionError`` 是 ``_force_close`` 取消写 future 后的竞态断言。
_ASSERTION_TOLERANT_CALLBACKS = frozenset(
    {
        "_ProactorBasePipeTransport._loop_writing",
        "_ProactorBaseWritePipeTransport._loop_writing",
        "_ProactorDatagramTransport._loop_writing",
    }
)
_BENIGN_EXCEPTIONS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _callback_name(context: dict[str, Any]) -> str:
    handle = context.get("handle")
    callback = getattr(handle, "_callback", None)
    if callback is None:
        return ""
    qualname = getattr(callback, "__qualname__", "")
    if qualname:
        return str(qualname)
    return str(getattr(callback, "__name__", "") or "")


def is_benign_proactor_error(context: dict[str, Any]) -> bool:
    """只认 Proactor 传输层清理回调里的连接重置类异常。"""
    callback = _callback_name(context)
    if callback not in _BENIGN_CALLBACKS:
        return False
    exc = context.get("exception")
    if isinstance(exc, _BENIGN_EXCEPTIONS):
        return True
    return isinstance(exc, AssertionError) and callback in _ASSERTION_TOLERANT_CALLBACKS


def handle_loop_exception(loop: Any, context: dict[str, Any]) -> None:
    if is_benign_proactor_error(context):
        exception = context.get("exception")
        loguru.logger.bind(module_name=_MODULE).debug(
            "已忽略 Windows Proactor 连接清理噪声",
            callback=_callback_name(context),
            error=f"{type(exception).__name__}: {exception}",
        )
        return
    loop.default_exception_handler(context)


def install_loop_exception_handler(loop: Any) -> None:
    """在主事件循环上安装异常处理器；其余异常仍走 asyncio 默认处理。"""
    loop.set_exception_handler(handle_loop_exception)
