from __future__ import annotations

from types import SimpleNamespace

import loguru

from neobot_app.observability import loop_errors
from neobot_app.observability.logging import configure_loguru


class _ProactorBasePipeTransport:
    """类名与 asyncio.proactor_events 的回调 ``__qualname__`` 对齐。"""

    def _loop_writing(self, fut=None) -> None: ...

    def _call_connection_lost(self, exc) -> None: ...


def _context(callback, exc) -> dict:
    return {
        "message": f"Exception in callback {callback!r}",
        "exception": exc,
        "handle": SimpleNamespace(_callback=callback),
    }


class _Loop:
    def __init__(self) -> None:
        self.forwarded: list[dict] = []
        self.handler = None

    def default_exception_handler(self, context: dict) -> None:
        self.forwarded.append(context)

    def set_exception_handler(self, handler) -> None:
        self.handler = handler


def test_connection_reset_in_proactor_callbacks_is_swallowed() -> None:
    transport = _ProactorBasePipeTransport()
    loop = _Loop()

    for callback in (transport._loop_writing, transport._call_connection_lost):
        loop_errors.handle_loop_exception(loop, _context(callback, ConnectionResetError(10054, "reset")))

    assert loop.forwarded == []


def test_write_race_assertion_is_swallowed() -> None:
    """``_force_close`` 取消写 future 后 ``_loop_writing`` 的竞态断言是良性噪声。"""
    transport = _ProactorBasePipeTransport()
    loop = _Loop()

    loop_errors.handle_loop_exception(loop, _context(transport._loop_writing, AssertionError()))

    assert loop.forwarded == []


def test_connection_lost_assertion_is_not_swallowed() -> None:
    transport = _ProactorBasePipeTransport()
    loop = _Loop()
    context = _context(transport._call_connection_lost, AssertionError())

    loop_errors.handle_loop_exception(loop, context)

    assert loop.forwarded == [context]


def test_other_errors_in_proactor_callbacks_are_forwarded() -> None:
    transport = _ProactorBasePipeTransport()
    loop = _Loop()
    context = _context(transport._loop_writing, ValueError("boom"))

    loop_errors.handle_loop_exception(loop, context)

    assert loop.forwarded == [context]


def test_connection_reset_outside_proactor_callbacks_is_forwarded() -> None:
    loop = _Loop()

    def user_callback() -> None: ...

    context = _context(user_callback, ConnectionResetError(10054, "reset"))
    loop_errors.handle_loop_exception(loop, context)

    assert loop.forwarded == [context]


def test_missing_handle_is_forwarded() -> None:
    loop = _Loop()
    context = {"message": "unexpected", "exception": ConnectionResetError(10054, "reset")}

    loop_errors.handle_loop_exception(loop, context)

    assert loop.forwarded == [context]


def test_swallowed_noise_logs_debug_not_error(tmp_path) -> None:
    """被吞掉的噪声留一条 DEBUG 线索，且不产生 ERROR（不会唤醒自修复）。"""
    log_dir = tmp_path / "logs"
    configure_loguru(log_dir)
    try:
        loop = _Loop()
        transport = _ProactorBasePipeTransport()
        loop_errors.handle_loop_exception(loop, _context(transport._loop_writing, ConnectionResetError(10054, "reset")))
    finally:
        loguru.logger.remove()

    content = (log_dir / "neobot.log").read_text(encoding="utf-8")
    assert "Proactor" in content
    assert "| ERROR" not in content


def test_install_sets_handler_on_loop() -> None:
    loop = _Loop()

    loop_errors.install_loop_exception_handler(loop)

    assert loop.handler is loop_errors.handle_loop_exception
