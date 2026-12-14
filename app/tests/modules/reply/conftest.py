"""reply 模块的测试隔离。

回复管线把对话历史交给 Agno 的 session（SQLite，默认 ``<DATA_DIR>/agno/sessions.db``）。
会话是按「会话键」长期存在的：不隔离的话，一个用例写下的历史会漏进下一个用例
（同一个 queue_key 会读到上一条用例的消息），还会在仓库数据目录里留下库文件。

这里把会话库按用例落到临时目录，并在用例结束后丢掉单例。
"""

from __future__ import annotations

from typing import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolate_agno_sessions(tmp_path, monkeypatch) -> Iterator[None]:
    """每个用例一份独立的 Agno 会话库。"""
    from neobot_app.reply.agno_adapter import session as agno_session

    agno_session.reset_session_store()
    monkeypatch.setenv(agno_session.ENV_SESSION_DB_PATH, str(tmp_path / "agno" / "sessions.db"))
    monkeypatch.delenv(agno_session.ENV_SESSIONS_ENABLED, raising=False)
    agno_session.configure_session_store(path=tmp_path / "agno" / "sessions.db", enabled=True)
    try:
        yield
    finally:
        agno_session.reset_session_store()
