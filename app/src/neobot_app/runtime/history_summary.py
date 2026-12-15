"""聊天历史总结（history compaction）：跨管线重建的滚动记忆（**纯内存**）。

## 什么时候压缩

只在**管线被静默销毁**的那一刻触发一次，别处不触发（见
``reply/orchestrator_parts/agent_pipeline.py`` 的两个 ``*_pipeline_tail`` 调用的
``agent_prompt._schedule_history_compaction``）：管线在回复后挂起等新消息，静默超过
``chat.group_chat_suspend_wait_seconds`` / ``private_chat_suspend_wait_seconds``
（默认 4 小时）才销毁，销毁时把该会话的历史压一遍。取消、致命错误等其它结束路径不压缩。

## 压缩哪些消息

该会话的消息流 = 队列淘汰缓冲（``pending_evicted_entries``）+ 队列窗口。只压「**最近
``chat.history_compaction_keep_messages``（默认 200）条之外**」的较早消息：

- 消息流总数 > 200 → ``compress_count = 总数 - 200``，最近 200 条永远是原文；
- 消息流总数 ≤ 200 → **不触发**（没东西可压，也绝不牺牲最近 200 条的原文）。

被压掉的那批消息用 ``verbose_tools=True`` 渲染（``agent_prompt._history_transcript``）：
工具调用的**工具名 / 成败 / arguments / result** 与产生它的那轮 assistant **思考内容**
（``SelfSentToolCall.reasoning``）都随 transcript 进总结，否则「Bot 当时查了什么、发过
什么、为什么这么决定」在总结里无从还原。最近 200 条不进 transcript —— 它们的原文与
工具细节原样留在 ``prompt/role_messages.py`` 重建出的角色消息里。

## 总结存在哪

**纯内存**：进程内按 queue_key 保存，不落盘、无文件 —— 进程一退就没了（重启从零累积）。
不重启时，下一次压缩会把**上一份总结**一起交给模型滚动合并（``previous_summary``），
所以反复压缩是「滚动累积」而不是「每次都从零开始」。

## 与回复的关系

压缩在后台静默执行、不阻塞回复：触发压缩的那次销毁已经把管线结束了，下一轮消息到达时
重建管线，读到的是**当时内存里的总结**（后台任务还没跑完就读旧的）。被总结覆盖的消息
不再渲染，未覆盖的照常渲染 —— 一条消息都不会因为「压缩正在跑」而丢。

## 与自动记忆压缩同源

压缩指令、请求拼装与 provider 调用全部复用 ``runtime/compact.py``（``COMPACT_INSTRUCTIONS``
/ ``compact_request_messages`` / ``request_compact``），这里只在共享指令后附一段
「rolling 合并旧总结 + 输出 ≤ target_chars」的说明（``HISTORY_SUMMARY_RULES``），
不维护第二套压缩提示词。

## 不设截止时间

本模块不做 ``asyncio.wait_for`` 一类的自我超时，压缩能跑多久由模型 provider 自己的
HTTP/SDK 超时决定。上游超时（``TimeoutError`` / SDK 的 ``*Timeout*`` 异常）会被
:func:`is_upstream_timeout` 识别出来，与一般失败分开记：只有它才标记 ``timeout``。
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from neobot_app.runtime.compact import request_compact

#: 已覆盖身份集合的上限（超出丢最旧的）。
#:
#: 安全的原因：覆盖是「从最旧往前」单调推进的，被丢掉的旧身份对应的消息早已被队列
#: 淘汰、也不会再出现在窗口里，因此不会重新进入压缩候选。
MAX_COVERED_KEYS = 4000
#: 有效总结的最短字符数：更短的输出视为 provider 没干活，走失败回退。
MIN_SUMMARY_CHARS = 20
#: 总结里的省略号（硬截断时补在末尾，计入 target_chars 预算）。
TRUNCATION_MARK = "…"

#: 默认值，与 config/schemas/bot_parts/chat.py 的字段默认一致
DEFAULT_COMPACTION_KEEP_MESSAGES = 200
DEFAULT_COMPACTION_TARGET_CHARS = 10000

#: 一次总结尝试的结果状态。``timeout`` 只用于**模型上游自己超时**，不用于本地截止时间。
SUMMARY_STATUS_OK = "ok"
SUMMARY_STATUS_TIMEOUT = "timeout"
SUMMARY_STATUS_FAILED = "failed"

#: 历史压缩任务的状态机取值（后台异步执行，见 reply/orchestrator_parts/agent_prompt.py）。
COMPACTION_STATE_IDLE = "idle"
COMPACTION_STATE_RUNNING = "running"
COMPACTION_STATE_OK = "ok"
COMPACTION_STATE_TIMEOUT = "timeout"
COMPACTION_STATE_FAILED = "failed"
COMPACTION_STATE_CANCELLED = "cancelled"
COMPACTION_STATE_SKIPPED = "skipped"

#: 附在共享 ``COMPACT_INSTRUCTIONS`` 之后的 rolling 说明（历史压缩唯一的一段自有规则）。
#:
#: 章节结构与标记全部沿用共享指令，这里只补三件共享指令不知道的事：
#: 1. 这是**滚动**总结 —— 上一份总结要合并进来，不是追加；
#: 2. 整个输出必须 ≤ target_chars（历史总结是跨管线长期携带的，必须封顶）；
#: 3. transcript 里的工具调用行（``[工具调用] 名字 成功/失败 · 参数=… · 结果=… ·
#:    思考=…``）与那轮 assistant 的思考**必须被折进总结**：那些消息压完就不再渲染，
#:    总结是它们唯一的活口。
HISTORY_SUMMARY_RULES = (
    "This is a ROLLING summary of a long chat session: the earlier messages have already "
    "been dropped from the context window and survive only through this summary. If a "
    "PREVIOUS SUMMARY is given above, fold it into the new one (do not append, do not "
    "restate it word for word) and keep the facts that still matter. Read the sections "
    "above as chat-oriented buckets: participants, topics and facts, decisions and "
    "outcomes, open threads, verbatim quotes. Keep every section heading in order and "
    "write (none) when a section is empty. "
    "Tool calls appear as lines like "
    "'[工具调用] name 成功/失败 · 参数=... · 结果=... · 思考=...': what the assistant "
    "searched, read, wrote or sent, with the arguments and results that still matter, "
    "plus the reasoning behind a decision, must be folded into the matching sections - "
    "after this checkpoint those lines are gone and the summary is all that is left of "
    "them. Drop only the noise (repeated identical calls, empty results). "
    "Output ONLY the summary (no preamble, no code fences). The whole output MUST be "
    "<= {target_chars} characters."
)

#: 超长时附在请求后面的收紧说明（重试一次用）。
_OVERSHOOT_RULES = (
    "Your previous answer was {overshoot} characters, over the {target_chars}-character "
    "limit. Rewrite it more aggressively: keep decisions, facts, names, numbers and open "
    "threads; drop small talk, repetition and formatting noise. The output MUST be "
    "<= {target_chars} characters."
)


# ── 记录与存储 ──────────────────────────────────────────────────────


@dataclass
class HistorySummary:
    """一个会话（queue_key）当前生效的历史总结。"""

    queue_key: str
    summary: str
    #: 已被这份总结覆盖的队列条目身份（见 MessageQueue.entry_identity）
    covered_keys: tuple[str, ...] = ()
    #: 覆盖水位：被覆盖消息里最大的 OneBot message_id（无 id 的条目不计）
    max_covered_message_id: int | None = None
    #: 累计被覆盖的条目数（快照值，仅用于观测/面板）
    covered_count: int = 0
    #: 最后更新时间戳（epoch 秒）
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        self.covered_keys = tuple(str(key) for key in self.covered_keys)
        self.covered = frozenset(self.covered_keys)

    def covers(self, identity: str) -> bool:
        """该条目身份是否已被这份总结覆盖（不该再渲染/再压缩）。"""
        return identity in self.covered


@dataclass
class CompactionState:
    """某会话最近一次后台历史压缩的状态（观测/排查用，不参与决策）。

    状态机：``idle`` → ``running`` → ``ok`` / ``timeout`` / ``failed`` / ``cancelled``；
    已有任务在跑时再次触发只记 ``skipped``（单飞），不改变在跑任务的状态。
    """

    queue_key: str
    state: str = COMPACTION_STATE_IDLE
    #: 本次要压缩的条目数
    candidates: int = 0
    #: 被总结覆盖的条目总数（成功时才有）
    covered: int = 0
    #: 新总结的字符数（成功时才有）
    summary_chars: int = 0
    #: 失败/超时的原因（成功时为空）
    error: str = ""
    #: 任务开始 / 结束的 epoch 秒
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "queue_key": self.queue_key,
            "state": self.state,
            "candidates": self.candidates,
            "covered": self.covered,
            "summary_chars": self.summary_chars,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class HistorySummaryStore:
    """按 queue_key 的**纯内存**历史总结存储。

    没有文件、没有 ``os.replace``、没有目录 —— 压缩结果不存盘：进程一退就全丢
    （重启后从零累积），这是设计要求而不是缺陷。实例本身是进程级的（编排器持有
    一个），所以「重启」= 新进程 = 空存储。
    """

    def __init__(self) -> None:
        self._records: dict[str, HistorySummary] = {}

    def load(self, queue_key: str) -> HistorySummary | None:
        """读取该会话当前的历史总结；没有就返回 None（不抛异常）。"""
        key = str(queue_key or "")
        if not key:
            return None
        return self._records.get(key)

    def save(self, record: HistorySummary) -> bool:
        """写入内存（覆盖同名 key）；空 summary 拒绝写入，返回 False。"""
        key = str(getattr(record, "queue_key", "") or "")
        if not key or not str(record.summary or "").strip():
            return False
        self._records[key] = record
        return True

    def delete(self, queue_key: str) -> bool:
        return self._records.pop(str(queue_key or ""), None) is not None

    def clear(self) -> None:
        """清空全部会话的总结（测试/关停用）。"""
        self._records.clear()

    def keys(self) -> tuple[str, ...]:
        return tuple(self._records)


# ── 触发与切分 ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class HistoryCompactionPlan:
    """本轮压缩决策：是否触发、压最早的多少条、保留最近多少条原文。"""

    triggered: bool = False
    compress_count: int = 0
    total: int = 0
    keep_recent: int = DEFAULT_COMPACTION_KEEP_MESSAGES


def normalize_keep_messages(value: Any) -> int:
    """保留条数的合法性：只接受正整数，其余（0/负数/非数值）回落默认 200。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_COMPACTION_KEEP_MESSAGES
    return value if value > 0 else DEFAULT_COMPACTION_KEEP_MESSAGES


def normalize_target_chars(target_chars: Any) -> int:
    if isinstance(target_chars, bool) or not isinstance(target_chars, int):
        return DEFAULT_COMPACTION_TARGET_CHARS
    return target_chars if target_chars > 0 else DEFAULT_COMPACTION_TARGET_CHARS


def plan_history_compaction(
    *,
    total: int,
    keep_recent: Any = DEFAULT_COMPACTION_KEEP_MESSAGES,
) -> HistoryCompactionPlan:
    """决定本轮压缩多少条。

    ``total`` 是该会话消息流里**还没被总结覆盖**的条目数（队列淘汰缓冲 + 队列窗口）。

    - ``total <= keep_recent`` → **不触发**：最近 keep_recent 条（默认 200）保留原文；
    - ``total > keep_recent`` → 压掉 ``total - keep_recent`` 条（最早的那些），
      最近 keep_recent 条照常渲染。
    """
    count_total = max(0, int(total))
    keep = normalize_keep_messages(keep_recent)
    if count_total <= keep:
        return HistoryCompactionPlan(
            triggered=False, compress_count=0, total=count_total, keep_recent=keep
        )
    return HistoryCompactionPlan(
        triggered=True,
        compress_count=count_total - keep,
        total=count_total,
        keep_recent=keep,
    )


def merge_covered_keys(existing: Iterable[str], added: Iterable[str]) -> tuple[str, ...]:
    """合并已覆盖身份，去重并保留顺序；超过上限时丢最旧的。"""
    ordered: dict[str, None] = {}
    for key in existing:
        ordered.setdefault(str(key), None)
    for key in added:
        ordered.setdefault(str(key), None)
    keys = list(ordered)
    if len(keys) > MAX_COVERED_KEYS:
        keys = keys[-MAX_COVERED_KEYS:]
    return tuple(keys)


def max_message_id(entries: Iterable[Any]) -> int | None:
    """条目集合里最大的 OneBot message_id（用于覆盖水位；无 id 的条目跳过）。"""
    best: int | None = None
    for entry in entries:
        message = getattr(entry, "message", None)
        message_id = getattr(message, "message_id", None)
        if isinstance(message_id, int) and not isinstance(message_id, bool):
            if best is None or message_id > best:
                best = message_id
    return best


# ── 总结生成 ────────────────────────────────────────────────────────


def truncate_to_budget(text: str, budget: int) -> str:
    """把文本硬截断到 ``budget`` 字符以内（含省略号，绝不超限）。"""
    value = str(text or "").strip()
    limit = int(budget or 0)
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return value[:1]
    return value[: limit - len(TRUNCATION_MARK)].rstrip() + TRUNCATION_MARK


def _previous_summary_block(previous: str) -> str:
    return f"PREVIOUS SUMMARY (fold it into the new one):\n{previous}"


def is_upstream_timeout(exc: BaseException | None) -> bool:
    """异常是否来自「模型上游自己的超时」。

    本模块**不设任何截止时间**（没有 ``asyncio.wait_for``）：压缩跑多久由 provider
    自己的 HTTP / SDK 超时决定。这里只负责把那种超时与一般失败区分开：内建
    ``TimeoutError``（3.11+ 起 ``asyncio.TimeoutError`` 就是它的别名）与 provider
    SDK 的 ``*Timeout*`` 异常（httpx.TimeoutException、APITimeoutError 等）都算。
    """
    if exc is None:
        return False
    if isinstance(exc, TimeoutError):
        return True
    return any("timeout" in cls.__name__.lower() for cls in type(exc).__mro__)


@dataclass(frozen=True)
class SummaryOutcome:
    """一次历史总结尝试的结果：正文（成功才有）+ 状态 + 错误描述。"""

    summary: str | None = None
    status: str = SUMMARY_STATUS_FAILED
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.summary is not None

    @property
    def timed_out(self) -> bool:
        return self.status == SUMMARY_STATUS_TIMEOUT


def _failure_outcome(
    reason: str, exc: BaseException | None = None
) -> SummaryOutcome:
    status = (
        SUMMARY_STATUS_TIMEOUT if is_upstream_timeout(exc) else SUMMARY_STATUS_FAILED
    )
    return SummaryOutcome(status=status, error=reason)


async def summarize_history_attempt(
    provider: Any,
    *,
    transcript: str,
    previous_summary: str = "",
    target_chars: int = DEFAULT_COMPACTION_TARGET_CHARS,
) -> SummaryOutcome:
    """把「新消息 + 旧总结」压成一份 ≤ ``target_chars`` 的滚动总结。

    压缩指令与 provider 调用全部走 ``runtime/compact.py`` 的共享链路
    （``COMPACT_INSTRUCTIONS`` + ``request_compact``），这里只附加 rolling 说明与
    长度预算。

    返回 :class:`SummaryOutcome`：成功时 ``summary`` 为正文、``status="ok"``；
    上游超时 ``status="timeout"``；其余失败（provider 不可用 / 抛错 / 空内容 /
    内容过短）``status="failed"``。失败时 ``summary`` 一律为 None —— 调用方据此
    保留旧总结、照常渲染消息，绝不因压缩失败而丢消息。

    超长处理：先带上「你上次输出超了 N 字」重试一次，仍超长就硬截断到预算内，
    因此成功返回的长度保证 ``<= target_chars``。
    """
    source = str(transcript or "").strip()
    budget = normalize_target_chars(target_chars)
    if not source:
        return _failure_outcome("empty transcript")
    if provider is None or not callable(getattr(provider, "chat", None)):
        return _failure_outcome("provider unavailable")
    previous = str(previous_summary or "").strip()
    rules = HISTORY_SUMMARY_RULES.replace("{target_chars}", str(budget))
    outcome = await request_compact(
        provider,
        transcript=source,
        preamble=_previous_summary_block(previous) if previous else "",
        extra_rules=rules,
    )
    candidate = outcome.text
    if candidate is None:
        return _failure_outcome(outcome.reason or "empty response", outcome.error)
    if len(candidate) > budget:
        retry = await request_compact(
            provider,
            transcript=source,
            preamble=_previous_summary_block(previous) if previous else "",
            extra_rules=(
                f"{rules}\n\n"
                + _OVERSHOOT_RULES.replace(
                    "{overshoot}", str(len(candidate))
                ).replace("{target_chars}", str(budget))
            ),
        )
        if retry.text:
            candidate = retry.text
    candidate = truncate_to_budget(candidate, budget)
    if len(candidate) < MIN_SUMMARY_CHARS:
        return _failure_outcome("summary too short")
    return SummaryOutcome(summary=candidate, status=SUMMARY_STATUS_OK)


async def summarize_history(
    provider: Any,
    *,
    transcript: str,
    previous_summary: str = "",
    target_chars: int = DEFAULT_COMPACTION_TARGET_CHARS,
) -> str | None:
    """只要正文的简写：失败（含上游超时）返回 None，细节用
    :func:`summarize_history_attempt`。"""
    outcome = await summarize_history_attempt(
        provider,
        transcript=transcript,
        previous_summary=previous_summary,
        target_chars=target_chars,
    )
    return outcome.summary


def build_record(
    *,
    queue_key: str,
    summary: str,
    covered_keys: Sequence[str],
    max_covered_message_id: int | None,
    covered_count: int,
    now: float | None = None,
) -> HistorySummary:
    """构造一份要写进内存的总结记录（时间戳默认当前时间）。"""
    stamped = time.time() if now is None else float(now)
    return HistorySummary(
        queue_key=str(queue_key),
        summary=str(summary).strip(),
        covered_keys=tuple(str(key) for key in covered_keys),
        max_covered_message_id=max_covered_message_id,
        covered_count=max(0, int(covered_count)),
        updated_at=stamped,
    )


__all__ = [
    "COMPACTION_STATE_CANCELLED",
    "COMPACTION_STATE_FAILED",
    "COMPACTION_STATE_IDLE",
    "COMPACTION_STATE_OK",
    "COMPACTION_STATE_RUNNING",
    "COMPACTION_STATE_SKIPPED",
    "COMPACTION_STATE_TIMEOUT",
    "DEFAULT_COMPACTION_KEEP_MESSAGES",
    "DEFAULT_COMPACTION_TARGET_CHARS",
    "HISTORY_SUMMARY_RULES",
    "MAX_COVERED_KEYS",
    "MIN_SUMMARY_CHARS",
    "SUMMARY_STATUS_FAILED",
    "SUMMARY_STATUS_OK",
    "SUMMARY_STATUS_TIMEOUT",
    "CompactionState",
    "HistoryCompactionPlan",
    "HistorySummary",
    "HistorySummaryStore",
    "SummaryOutcome",
    "build_record",
    "is_upstream_timeout",
    "max_message_id",
    "merge_covered_keys",
    "normalize_keep_messages",
    "normalize_target_chars",
    "plan_history_compaction",
    "summarize_history",
    "summarize_history_attempt",
    "truncate_to_budget",
]
