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

**裁剪策略**（见 :meth:`AgnoSessionStore.trim_history`）：Agno 的 ``get_messages(limit=N)``
取的是「最后 N 条」，会话一超过上限，回放窗口的头每轮就滑掉几条 → 前缀缓存每轮全灭。
所以这里不等它滑动，而是在超过上限时**一次性裁到 70%**（整 run 删除最旧的），让回放窗口
在两次裁剪之间保持纯追加，前缀稳定。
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

    工具调用/回执**只按 id 对齐、不比正文**：同一条工具结果在两条写入路径上的
    渲染不同——Agno session 存工具返回的原始文本，队列重建时则渲染成
    ``{"ok": true, ...}`` 包装回执（见 ``_agno_result_to_dict`` 与
    ``role_messages._render_tool_call_history``）。若把正文纳入指纹，
    管线重建时 ``known_prefix_length`` 会在第一条工具结果处提前 ``break``，
    把后面已经入库的一整段重新当增量发进 session，写出重复的 ``tool_call_id``
    → 上游严格校验直接 400（且每轮自我强化）。id 由调用本身决定，跨渲染稳定；
    带 tool_calls 的 assistant 消息同理按调用 id 对齐。
    """
    role_text = str(role or "")
    calls: list[str] = []
    for call in tool_calls or ():
        if isinstance(call, Mapping):
            calls.append(str(call.get("id") or ""))
    call_id_text = str(tool_call_id or "")
    if role_text == "tool" and call_id_text:
        return (role_text, "", (), call_id_text)
    if role_text == "assistant" and any(calls):
        return (role_text, "", tuple(calls), "")
    return (
        role_text,
        _plain_text(content),
        tuple(calls),
        call_id_text,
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


def _strict_prefix_length(
    window: Sequence[Mapping[str, Any]], known: Sequence[tuple[str, str, tuple[str, ...], str]]
) -> int:
    """严格判据：头部未命中跳过，一旦匹配到过再未命中就停。"""
    pointer = 0
    matched_through = 0
    started = False
    for position, message in enumerate(window):
        signature = dict_signature(message)
        for index in range(pointer, len(known)):
            if known[index] == signature:
                pointer = index + 1
                matched_through = position + 1
                started = True
                break
        else:
            if started:
                break
            # 头部残留的「已被裁剪掉的老消息」：跳过，继续往后匹配。
            continue
    return matched_through


def known_prefix_length(
    window: Sequence[Mapping[str, Any]], known: Sequence[tuple[str, str, tuple[str, ...], str]]
) -> int:
    """窗口里有多少条消息 Agno 会话已经见过（按顺序做子序列匹配）。

    返回值是**窗口坐标**：最后一个命中的窗口消息的位置 + 1（即窗口里视为「已见」的
    条数，调用方直接拿它当 ``sent_through = skip + 返回值`` 切增量）。注意不能返回
    会话里的位置：会话与窗口中间可能隔着尾部上下文块、工具回执等窗口里没有的消息，
    也可能因为裁剪少了头部消息，两套坐标并不一致。

    **头部未命中要容忍**：会话被 trim 过（见 :meth:`AgnoSessionStore.trim_history`）之后，
    窗口头部会残留几条已经不在会话里的老消息。此时如果照旧「找不到就停」，就会返回 0 →
    整段窗口重发一次并写进会话，前缀缓存全灭。所以从头扫描时，还没匹配到任何一条的
    「未命中」直接跳过（continue），只把它当作被裁掉的老消息。

    **匹配中断后的重新对齐（尾部锚定）**：同一个消息在会话与窗口里可能是两种渲染形态
    （非工具消息的正文也可能被压缩改写），指纹对不上但后面的消息仍然在会话里。老实现
    一遇到未命中就停，水位线落在窗口中间 → ``_turn_delta`` 把已经入库的后半段当增量
    重发 → 同一个 ``tool_call_id`` 重复 → 严格上游 400，而且失败还会继续写脏。

    但「继续往后匹配」不能无条件接受：新管线重建时窗口是**独立的新消息列表**（历史
    由 Agno 回放），里面可能恰好含与会话前文相同的样板块（时间块 / 固定提醒），
    盲目重新对齐会把真正的新消息（例如上一轮提醒）误判成已见而漏发。因此重新对齐
    还要同时满足两个条件：

    * 两段匹配之间的**跳过条数相等**（窗口里失配的条数 == known 里被越过的条数）——
      这只在「同一批消息、只是渲染形态不同」时成立；夹了一条全新消息再对齐到重复块
      会被拒绝；
    * 并且把 ``known`` 的尾部也全部消化掉（``pointer == len(known)``）—— 那才说明
      窗口是同一时间线的延续。

    任一条件不满足就退回严格判据。
    """
    if not window or not known:
        return 0
    strict = _strict_prefix_length(window, known)

    pointer = 0
    matched_through = 0
    started = False
    had_mismatch = False
    aligned = True
    prev_position: int | None = None
    prev_index: int | None = None
    for position, message in enumerate(window):
        signature = dict_signature(message)
        found_index: int | None = None
        for index in range(pointer, len(known)):
            if known[index] == signature:
                found_index = index
                break
        if found_index is None:
            if started:
                had_mismatch = True
            continue
        if prev_position is not None and prev_index is not None:
            skipped_window = position - prev_position - 1
            skipped_known = found_index - (prev_index + 1)
            if skipped_window != skipped_known:
                # 跳过的条数对不上：不是渲染差异，后面还有真正的新消息/重复样板块。
                aligned = False
                break
        pointer = found_index + 1
        matched_through = position + 1
        prev_position = position
        prev_index = found_index
        started = True

    if not had_mismatch:
        return strict
    if aligned and pointer == len(known) and matched_through > strict:
        return matched_through
    return strict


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
        #: 每个会话当前可回放（非 history）消息条数的进程内估计：读会话时校准、
        #: 每跑完一轮按实际写入条数累加。用于在没有整库读取的情况下判断「该裁了」。
        self._live_counts: dict[str, int] = {}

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
        self._live_counts.clear()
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
        # 刚读过会话：顺手校准「可回放消息条数」估计（重建点之后的逐轮裁剪判定用它）
        self._live_counts[session_id] = len(signatures)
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
            deleted = bool(await db.delete_session(session_id=session_id))
        except Exception:  # noqa: BLE001 - 清理失败按未清理处理
            return False
        if deleted:
            self._live_counts.pop(session_id, None)
        return deleted

    def note_messages_added(self, session_id: str, count: int) -> None:
        """登记本会话又写进了多少条可回放消息（供 :meth:`maybe_trim_history` 判定）。

        只更新「已经读过一次会话」的会话的计数：计数未知时保持未知，下一次
        ``known_prefix`` / ``trim_history`` 读库时再校准，不凭空猜。
        """
        if not session_id or count <= 0:
            return
        current = self._live_counts.get(session_id)
        if current is None:
            return
        self._live_counts[session_id] = current + int(count)

    async def maybe_trim_history(self, session_id: str, *, max_messages: int | None = None) -> int:
        """每轮模型调用前的轻量裁剪检查：计数超上限才真正读库裁剪。

        为什么需要它：``trim_history`` 只在管线重建点跑，而一条管线（群聊挂起等待 /
        私聊连续会话）可以持续很多轮。中途会话涨过回放上限后，Agno 的
        ``get_messages(limit=N)`` 又会开始每轮滑窗、前缀缓存每轮全灭。这里用进程内计数
        做 O(1) 判断，超了就在**下一轮调用之前**裁掉（代价只剩裁剪当轮的一次失配）。
        计数未知（进程刚起 / 没读过会话）时返回 0，什么都不做。
        """
        if not self.enabled:
            return 0
        count = self._live_counts.get(session_id)
        if count is None:
            return 0
        cap = int(max_messages) if max_messages is not None else history_messages_limit()
        if cap <= 0 or count <= cap:
            return 0
        return await self.trim_history(session_id, max_messages=cap)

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

    async def trim_history(self, session_id: str, *, max_messages: int | None = None) -> int:
        """会话超出上限时，从最旧的 run 开始整 run 删掉，一次性裁到上限的 70%。

        Agno 的 ``get_messages(limit=N)`` 只取「最后 N 条」：会话一超过上限，每轮窗口头部
        就会滑掉几条 → 前缀缓存每轮全灭。这里改为主动裁：超过 ``cap`` 时删到 ``target``
        （``max(1, cap * 0.7)``），之后若干轮的回放窗口都是纯追加、前缀稳定，直到下一次裁。

        删除按**整 run** 进行（Agno 的删除粒度就是 ``delete_runs``），且按存储顺序（最旧
        在前）删。返回被删掉的非 history 消息条数；任何异常都返回 0——裁剪失败最多多花
        一点 token，绝不能阻塞回复。
        """
        cap = int(max_messages) if max_messages is not None else history_messages_limit()
        if cap <= 0 or not self.enabled:
            return 0
        try:
            db = self.db
        except Exception:  # 建库失败按「没有会话」处理
            return 0
        if db is None:
            return 0
        try:
            from agno.db.base import SessionType

            session = await db.get_session(
                session_id=session_id,
                session_type=SessionType.AGENT,
                runs_limit=None,
            )
            if session is None:
                return 0
            runs = list(getattr(session, "runs", None) or ())
            if not runs:
                return 0

            def live_messages(run: Any) -> int:
                # 与 Agno ``get_messages`` 的 skip_history_messages 口径一致：
                # 被标成 history 的消息不回放，也不该算进上限。
                return sum(
                    1 for message in (getattr(run, "messages", None) or ())
                    if not getattr(message, "from_history", False)
                )

            counts = [live_messages(run) for run in runs]
            total = sum(counts)
            if total <= cap:
                self._live_counts[session_id] = total
                return 0
            target = max(1, int(cap * 0.7))
            doomed: list[str] = []
            removed = 0
            remaining = total
            for run, count in zip(runs, counts):
                if remaining <= target:
                    break
                run_id = getattr(run, "run_id", None)
                if not run_id:
                    continue
                doomed.append(str(run_id))
                removed += count
                remaining -= count
            if not doomed:
                return 0
            await db.delete_runs(doomed)
            self._live_counts[session_id] = max(0, remaining)
            return removed
        except Exception:  # noqa: BLE001 - 裁剪是尽力而为，失败一律当作没裁
            return 0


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
