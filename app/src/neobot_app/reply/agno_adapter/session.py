"""Agno 会话存储：对话历史归 Agno 的 session（SQLite），NeoBot 只喂增量。

历史归属（本模块即契约的落点）：

* **Agno session 是对话历史的唯一真相源**——同一 ``session_id``（``neobot:<会话键>``）
  的多次 run 共享一份历史，模型看到的上一轮工具调用、工具结果、自己发过的话都来自
  这里，而不是 NeoBot 每轮重新注入。
* **NeoBot 的队列只用来构造提示词与动态上下文**（system 提示词、群友档案、提醒块…），
  不再把整段聊天记录当消息重复塞给 Agno。
* 同一会话的 Agent 每轮都是新建的（工具表/提示词每轮都变），因此 db 与 ``session_id``
  必须跨 Agent 实例稳定：db 由本模块按进程单例持有，落盘在
  ``<DATA_DIR>/agno/sessions.db``。

配置（都可禁用/改路径，默认启用）：

* ``NEOBOT_AGNO_SESSIONS=0``（``false``/``off``/``no``）——关闭会话持久化，退回
  「每轮全量注入」的旧行为（此时 Agno 不持有历史，编排器每轮发完整消息列表）。
* ``NEOBOT_AGNO_SESSION_DB`` —— 数据库文件路径（默认 ``DATA_DIR/agno/sessions.db``）。
* ``NEOBOT_AGNO_HISTORY_MESSAGES`` —— 回放的历史消息条数上限（默认 500；Agno 默认
  只回放最近 3 次 run，而这里一次 run 只跑一轮模型调用，必须显式放宽）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from os import environ
from pathlib import Path
from typing import Any

#: 数据目录下的默认落盘位置（与 bilibili/、prompts/ 等同级）
_DEFAULT_DIRNAME = "agno"
_DEFAULT_FILENAME = "sessions.db"

#: 会话持久化总开关（默认启用）
ENV_SESSIONS_ENABLED = "NEOBOT_AGNO_SESSIONS"
#: 数据库文件路径覆盖
ENV_SESSION_DB_PATH = "NEOBOT_AGNO_SESSION_DB"
#: 回放历史消息条数上限
ENV_HISTORY_MESSAGES = "NEOBOT_AGNO_HISTORY_MESSAGES"

#: 默认回放条数：足够覆盖一次长会话，又不至于把整段历史无限带进请求。
DEFAULT_HISTORY_MESSAGES = 500

#: 判断「会话已经见过哪些消息」时最多回看多少次 run（每次 run = 一轮模型调用）。
#: 超过这个窗口还不匹配就当作新消息重发一次——只会多花一点 token，不会丢历史。
_SEED_LOOKBACK_RUNS = 80

_FALSEY = frozenset({"0", "false", "off", "no", "none", ""})


def _env_flag(name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None:
        return default
    return raw.strip().casefold() not in _FALSEY


def history_messages_limit() -> int:
    """回放给模型的历史消息条数上限（``NEOBOT_AGNO_HISTORY_MESSAGES`` 可覆盖）。"""
    raw = environ.get(ENV_HISTORY_MESSAGES)
    if raw is None:
        return DEFAULT_HISTORY_MESSAGES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_HISTORY_MESSAGES
    return value if value > 0 else DEFAULT_HISTORY_MESSAGES


def default_session_db_path() -> Path:
    """会话库默认路径：``<DATA_DIR>/agno/sessions.db``。"""
    from neobot_app.core import DATA_DIR

    return Path(DATA_DIR) / _DEFAULT_DIRNAME / _DEFAULT_FILENAME


def session_id_for(queue_key: str) -> str:
    """会话键 → Agno session_id。

    刻意用**稳定会话键**（群号 / 好友 QQ），不用事件 id：换一个事件不该换一份历史，
    进程重启后同一会话仍能接着上一段对话。
    """
    return f"neobot:{queue_key}"


def _plain_text(content: Any) -> str:
    """把消息内容折成纯文本（与 Agno 侧比对时用的同一套归一化）。"""
    from .model import content_to_text

    return content_to_text(content)


def message_signature(
    role: Any, content: Any, tool_calls: Any = None, tool_call_id: Any = None
) -> tuple[str, str, tuple[str, ...], str]:
    """消息的比对指纹：角色 + 正文 + 工具调用 id + tool_call_id。

    「会话是否已经见过这条消息」只依赖这一个指纹：字符串是渲染层逐字节稳定的产物
    （缓存安全护栏保证），工具调用/回执靠 id 对齐，不需要猜内容。
    """
    calls: list[str] = []
    for call in tool_calls or ():
        if isinstance(call, Mapping):
            calls.append(str(call.get("id") or ""))
    return (
        str(role or ""),
        _plain_text(content),
        tuple(calls),
        str(tool_call_id or ""),
    )


def dict_signature(message: Mapping[str, Any]) -> tuple[str, str, tuple[str, ...], str]:
    """编排器消息 dict → 指纹。"""
    return message_signature(
        message.get("role"),
        message.get("content"),
        message.get("tool_calls"),
        message.get("tool_call_id"),
    )


def agno_signature(message: Any) -> tuple[str, str, tuple[str, ...], str]:
    """Agno ``Message`` → 指纹。"""
    return message_signature(
        getattr(message, "role", ""),
        getattr(message, "content", None),
        getattr(message, "tool_calls", None),
        getattr(message, "tool_call_id", ""),
    )


def known_prefix_length(
    window: Sequence[Mapping[str, Any]], known: Sequence[tuple[str, str, tuple[str, ...], str]]
) -> int:
    """窗口里有多少条消息 Agno 会话已经见过（按顺序做子序列匹配）。

    只按顺序前进：一旦某条窗口消息在会话剩余部分里找不到，后面全部当作新消息。
    这样「会话被裁剪过」「渲染模板改过」都只会让本轮多发一点（自愈），不会漏发；
    也不会因为消息重复出现而错配——匹配到就往前走，天然按顺序消耗。
    """
    if not window or not known:
        return 0
    pointer = 0
    matched = 0
    for message in window:
        signature = dict_signature(message)
        for index in range(pointer, len(known)):
            if known[index] == signature:
                pointer = index + 1
                matched += 1
                break
        else:
            break
    return matched


class AgnoSessionStore:
    """进程级 Agno 会话库：db 单例 + 按 session_id 串行化。"""

    def __init__(
        self,
        *,
        path: Path | str | None = None,
        enabled: bool | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._enabled = enabled
        self._db: Any = None
        self._loop: Any = None
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        override = environ.get(ENV_SESSION_DB_PATH)
        if override and override.strip():
            return Path(override.strip())
        return default_session_db_path()

    @property
    def enabled(self) -> bool:
        if self._enabled is not None:
            return self._enabled
        return _env_flag(ENV_SESSIONS_ENABLED, True)

    def configure(self, *, path: Path | str | None = None, enabled: bool | None = None) -> None:
        """改路径/开关；已建立的连接会被丢弃（下一次取 db 时重建）。"""
        if path is not None:
            self._path = Path(path)
        if enabled is not None:
            self._enabled = enabled
        self._drop()

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------
    def _drop(self) -> None:
        db, self._db, self._loop = self._db, None, None
        if db is None:
            return
        engine = getattr(db, "db_engine", None)
        try:
            sync_engine = getattr(engine, "sync_engine", None)
            if sync_engine is not None:
                sync_engine.dispose()
        except Exception:  # pragma: no cover - 关库失败不影响退出
            pass

    @property
    def db(self) -> Any | None:
        """Agno 会话库实例；关闭持久化时返回 None。"""
        if not self.enabled:
            return None
        loop = _running_loop()
        if self._db is not None and loop is not None and self._loop is not loop:
            # 事件循环换了（测试里每条用例一个新 loop）：旧连接池属于旧 loop，重建。
            self._drop()
        if self._db is None:
            from agno.db.sqlite.async_sqlite import AsyncSqliteDb

            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = AsyncSqliteDb(db_file=str(path))
            self._loop = loop
        return self._db

    async def close(self) -> None:
        db, self._db, self._loop = self._db, None, None
        if db is None:
            return
        try:
            await db.close()
        except Exception:  # pragma: no cover - 关库失败不影响退出
            pass

    # ------------------------------------------------------------------
    # 并发
    # ------------------------------------------------------------------
    def lock(self, session_id: str) -> asyncio.Lock:
        """同一会话的 run 串行化：两个并发 run 各写一份 session 会互相覆盖。"""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    # ------------------------------------------------------------------
    # 会话历史
    # ------------------------------------------------------------------
    async def known_prefix(self, session_id: str, window: Sequence[Mapping[str, Any]]) -> int:
        """窗口里有多少条消息本会话已经带过（0 表示会话是空的）。

        读失败一律当作「会话没有历史」，退回多发一次完整窗口——宁可多花 token，
        也不要让模型在没有历史的情况下继续对话。
        """
        if not window:
            return 0
        # 库文件还不存在 = 这个会话肯定没有历史：不要为了一次只读探测把库建出来。
        if not self.enabled or not self.path.exists():
            return 0
        try:
            signatures = await self.history_signatures(session_id)
        except Exception:
            return 0
        return known_prefix_length(window, signatures)

    async def clear_session(self, session_id: str) -> bool:
        """删除 Agno 会话历史（上下文被重写后让 session 从新上下文重建）。"""
        if not self.enabled:
            return False
        if not self.path.exists():
            return False
        db = self.db
        if db is None:
            return False
        try:
            return bool(await db.delete_session(session_id=session_id))
        except Exception:  # noqa: BLE001 - 清理失败按未清理处理
            return False

    async def history_signatures(self, session_id: str) -> list[tuple[str, str, tuple[str, ...], str]]:
        """会话已存的历史消息指纹（按时间顺序）。"""
        from agno.db.base import SessionType

        db = self.db
        if db is None:
            return []
        session = await db.get_session(
            session_id=session_id,
            session_type=SessionType.AGENT,
            runs_limit=_SEED_LOOKBACK_RUNS,
        )
        if session is None:
            return []
        getter = getattr(session, "get_messages", None)
        if not callable(getter):
            return []
        return [agno_signature(message) for message in getter()]


def _running_loop() -> Any:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


_STORE: AgnoSessionStore | None = None


def get_session_store() -> AgnoSessionStore:
    """进程级会话库单例（惰性创建，不打开连接）。"""
    global _STORE
    if _STORE is None:
        _STORE = AgnoSessionStore()
    return _STORE


def configure_session_store(
    *, path: Path | str | None = None, enabled: bool | None = None
) -> AgnoSessionStore:
    """在装配期固定会话库路径与开关（默认 ``DATA_DIR/agno/sessions.db``）。"""
    store = get_session_store()
    store.configure(path=path, enabled=enabled)
    return store


def reset_session_store() -> None:
    """丢弃单例（测试用）：下次取用会按当前环境变量重建。"""
    global _STORE
    if _STORE is not None:
        _STORE._drop()
    _STORE = None


__all__ = [
    "AgnoSessionStore",
    "DEFAULT_HISTORY_MESSAGES",
    "ENV_HISTORY_MESSAGES",
    "ENV_SESSIONS_ENABLED",
    "ENV_SESSION_DB_PATH",
    "agno_signature",
    "configure_session_store",
    "default_session_db_path",
    "dict_signature",
    "get_session_store",
    "history_messages_limit",
    "known_prefix_length",
    "message_signature",
    "reset_session_store",
    "session_id_for",
]
