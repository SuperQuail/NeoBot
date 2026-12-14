"""聊天历史总结（history compaction）：跨管线重建滚动累积、落盘持久化。

与 ``runtime/compact.py`` 的分工（两者共用 ``<compacted-summary>`` 检查点标记）：

- ``compact.py``：**单次会话内**的一次性压缩 —— 私聊 token 超限时把较早消息压成一条
  user 检查点，只活在当前 ``messages`` 列表里，不落盘；
- ``history_summary.py``（本模块）：**跨管线重建**的滚动总结 —— 消息量超过阈值（或队列
  已经开始淘汰旧消息）时，在重建聊天管线时把最早的 ``ratio`` 比例消息、连同该会话上一份
  总结一起压成一份 ≤ ``target_chars`` 的历史总结，落盘持久化（重启后继续沿用），
  重建时注入在聊天记录之前，被它覆盖的消息不再重复渲染/重复压缩。

三件东西：

1. ``HistorySummary`` / ``HistorySummaryStore``：按 queue_key 的 JSON 存储（原子写、容错、
   文件名安全化）。字段：总结正文、已覆盖条目身份（``covered_keys``）、水位
   （``max_covered_message_id`` / ``covered_count``）、``updated_at``；
2. ``plan_history_compaction``：什么时候触发、压多少条（纯函数，方便单测）；
3. ``summarize_history``：把「新消息 + 旧总结」交给主 provider 压成 ≤ target_chars 的总结，
   超长重试一次、再超就硬截断；provider 失败/返回异常/空一律返回 None（调用方保留旧总结）；
4. ``checkpoint_message``（来自 ``compact.py``）：把总结包成注入用的 user 检查点。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 相对 DATA_DIR 的存储目录：``<DATA_DIR>/chat_history/``
HISTORY_SUMMARY_DIR_NAME = "chat_history"
#: 文件名前缀：``history_summary_<安全化的 queue_key>.json``
FILE_PREFIX = "history_summary"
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
DEFAULT_COMPACTION_THRESHOLD = 500
DEFAULT_COMPACTION_RATIO = 0.6
DEFAULT_COMPACTION_TARGET_CHARS = 10000
#: ratio 的合法区间：0 或 >1 都视为配置错误，回落默认值
_MAX_RATIO = 1.0

HISTORY_SUMMARY_INSTRUCTIONS = """You maintain the rolling summary of a long chat session for this AI chat assistant. Older messages are dropped from the context window and are only preserved through this summary.

Merge the PREVIOUS SUMMARY (if any) with the NEW MESSAGES into ONE updated summary.

Output EXACTLY the Markdown structure below: keep every section, in order. Use terse bullets, not prose paragraphs. Write "(none)" for an empty section — never drop a section.

## Participants
- [who is in this conversation: names, ids, roles, relationships]

## Topics and Facts
- [what was discussed: facts, preferences, dates, numbers, plans, recurring jokes]

## Decisions and Outcomes
- [what was agreed, answered or done, and by whom]

## Open Threads
- [requests still unfinished, questions still unanswered, things promised]

## Verbatim Quotes
- [quotes that must survive word-for-word; exact names, paths, commands, ids]

Rules:
- Preserve exact identifiers, numbers, names, links and quotes; never invent facts.
- Drop small talk, greetings and repetition; keep everything that changes how the assistant should behave later.
- The PREVIOUS SUMMARY is already condensed: fold it in, do not just append.
- Output ONLY the summary (no preamble, no code fences).
- The whole output MUST be <= {target_chars} characters."""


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "queue_key": self.queue_key,
            "summary": self.summary,
            "covered_keys": list(self.covered_keys),
            "max_covered_message_id": self.max_covered_message_id,
            "covered_count": self.covered_count,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Any, *, queue_key: str) -> "HistorySummary | None":
        if not isinstance(payload, dict):
            return None
        summary = payload.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return None
        raw_keys = payload.get("covered_keys")
        covered_keys = tuple(
            str(item) for item in raw_keys if isinstance(item, str)
        ) if isinstance(raw_keys, list) else ()
        max_id = payload.get("max_covered_message_id")
        if not isinstance(max_id, int) or isinstance(max_id, bool):
            max_id = None
        count = payload.get("covered_count")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            count = len(covered_keys)
        updated_at = payload.get("updated_at")
        if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
            updated_at = 0.0
        return cls(
            queue_key=str(payload.get("queue_key") or queue_key),
            summary=summary.strip(),
            covered_keys=covered_keys,
            max_covered_message_id=max_id,
            covered_count=count,
            updated_at=float(updated_at),
        )


def safe_queue_stem(queue_key: str) -> str:
    """把 queue_key 变成安全的文件名主干（可读前缀 + 哈希后缀）。

    群号/openid 都可能是任意字符串（官方通道 openid 含 ``-`` 与大小写字母），
    既要防止路径穿越（``..`` / ``/``），也要避免两个不同 key 撞名，所以主体只留
    ``[0-9A-Za-z._-]``，再拼一段 sha256 前缀保证唯一。
    """
    text = str(queue_key or "")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", text).strip("._-")[:40] or "queue"
    return f"{cleaned}-{digest}"


class HistorySummaryStore:
    """按 queue_key 落盘的历史总结存储（JSON，原子写，读取全程容错）。

    ``root`` 不传时用 ``<DATA_DIR>/chat_history``（延迟解析：避免导入期就确定路径，
    测试可以直接注入 ``tmp_path`` 隔离）。
    """

    def __init__(self, root: Path | str | None = None) -> None:
        self._root = Path(root) if root is not None else None

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        # 延迟解析并走 get_data_dir()：正常部署即 DATA_DIR，测试用 NEOBOT_DATA_DIR
        # 就能整体隔离，不会把总结写进真实数据目录。
        from neobot_app.core.paths import get_data_dir

        return Path(get_data_dir()) / HISTORY_SUMMARY_DIR_NAME

    def path_for(self, queue_key: str) -> Path:
        return self.root / f"{FILE_PREFIX}_{safe_queue_stem(queue_key)}.json"

    def load(self, queue_key: str) -> HistorySummary | None:
        """读取该会话的历史总结；不存在/损坏/字段不合法一律返回 None（不抛异常）。"""
        if not str(queue_key or ""):
            return None
        path = self.path_for(queue_key)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            return None
        record = HistorySummary.from_dict(payload, queue_key=queue_key)
        if record is None:
            return None
        # 文件里的 queue_key 以文件名为准，避免手工改坏文件后串会话
        record.queue_key = str(queue_key)
        return record

    def save(self, record: HistorySummary) -> bool:
        """原子写入（同目录临时文件 + os.replace）；失败返回 False，不抛异常。"""
        if not str(record.queue_key or "") or not record.summary.strip():
            return False
        path = self.path_for(record.queue_key)
        temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(
                json.dumps(record.to_dict(), ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            os.replace(temp, path)
        except OSError:
            try:
                temp.unlink()
            except OSError:
                pass
            return False
        return True

    def delete(self, queue_key: str) -> bool:
        path = self.path_for(queue_key)
        try:
            path.unlink()
        except OSError:
            return False
        return True


# ── 触发与切分 ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class HistoryCompactionPlan:
    """本轮压缩决策：是否触发、压最早的多少条。"""

    triggered: bool = False
    compress_count: int = 0
    total: int = 0


def normalize_ratio(ratio: Any) -> float:
    """ratio 合法性：只接受 (0, 1] 的数值，其余回落默认 0.6。"""
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        return DEFAULT_COMPACTION_RATIO
    value = float(ratio)
    if not (0.0 < value <= _MAX_RATIO):
        return DEFAULT_COMPACTION_RATIO
    return value


def normalize_threshold(threshold: Any) -> int:
    if isinstance(threshold, bool) or not isinstance(threshold, int):
        return DEFAULT_COMPACTION_THRESHOLD
    return threshold if threshold > 0 else DEFAULT_COMPACTION_THRESHOLD


def normalize_target_chars(target_chars: Any) -> int:
    if isinstance(target_chars, bool) or not isinstance(target_chars, int):
        return DEFAULT_COMPACTION_TARGET_CHARS
    return target_chars if target_chars > 0 else DEFAULT_COMPACTION_TARGET_CHARS


def plan_history_compaction(
    *,
    total: int,
    ratio: Any = DEFAULT_COMPACTION_RATIO,
    threshold: Any = DEFAULT_COMPACTION_THRESHOLD,
    eviction_pending: bool = False,
) -> HistoryCompactionPlan:
    """决定本轮压缩多少条。

    ``total`` 是「还没被总结覆盖」的候选条目数（队列淘汰缓冲 + 队列窗口）。
    触发条件（满足任一）：

    - ``total`` 超过阈值（默认 500）；
    - 队列已经发生过淘汰（``eviction_pending``）—— 队列窗口比阈值小是常态（默认 200），
      这时「淘汰」就是「消息量已经超过上下文限制」的信号。

    触发后压最早的 ``ratio``（默认 60%），剩下的照常渲染。
    """
    count_total = max(0, int(total))
    if count_total <= 0:
        return HistoryCompactionPlan(triggered=False, compress_count=0, total=count_total)
    effective_ratio = normalize_ratio(ratio)
    effective_threshold = normalize_threshold(threshold)
    if count_total <= effective_threshold and not eviction_pending:
        return HistoryCompactionPlan(triggered=False, compress_count=0, total=count_total)
    # +1e-9 修浮点误差：0.6*35 = 20.999999999999996 应得 21 而不是 20
    compress_count = int(count_total * effective_ratio + 1e-9)
    compress_count = min(max(1, compress_count), count_total)
    return HistoryCompactionPlan(
        triggered=True, compress_count=compress_count, total=count_total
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


def _build_summary_request(
    *, previous: str, transcript: str, target_chars: int, overshoot: int = 0
) -> list[dict[str, str]]:
    parts: list[str] = []
    if previous:
        parts.append(f"PREVIOUS SUMMARY (merge it in, do not restate it):\n{previous}")
    parts.append(f"NEW MESSAGES:\n{transcript}")
    parts.append(HISTORY_SUMMARY_INSTRUCTIONS.replace("{target_chars}", str(target_chars)))
    if overshoot:
        parts.append(
            f"Your previous answer was {overshoot} characters, over the "
            f"{target_chars}-character limit. Rewrite it more aggressively: keep "
            "decisions, facts, names, numbers and open threads; drop small talk, "
            f"repetition and formatting noise. The output MUST be <= {target_chars} "
            "characters."
        )
    return [
        {"role": "system", "content": "You keep the rolling chat history summary for NeoBot."},
        {"role": "user", "content": "\n\n---\n".join(parts)},
    ]


async def _call_provider(provider: Any, messages: list[dict[str, str]], timeout: float) -> str | None:
    """调用一次主 provider 取总结正文；任何异常/畸形响应都返回 None。"""
    if provider is None or not callable(getattr(provider, "chat", None)):
        return None
    import asyncio

    try:
        response = await asyncio.wait_for(provider.chat(messages), timeout=max(1.0, float(timeout)))
    except Exception:
        return None
    if not isinstance(response, dict):
        return None
    content = response.get("content")
    if not isinstance(content, str):
        return None
    return _strip_code_fence(content)


def _strip_code_fence(text: str) -> str:
    candidate = str(text or "").strip()
    fence = chr(96) * 3
    if not candidate.startswith(fence):
        return candidate
    lines = candidate.splitlines()
    if lines and lines[0].startswith(fence):
        lines = lines[1:]
    if lines and lines[-1].strip() == fence:
        lines = lines[:-1]
    return "\n".join(lines).strip()


async def summarize_history(
    provider: Any,
    *,
    transcript: str,
    previous_summary: str = "",
    target_chars: int = DEFAULT_COMPACTION_TARGET_CHARS,
    timeout: float = 90.0,
) -> str | None:
    """把「新消息 + 旧总结」压成一份 ≤ ``target_chars`` 的滚动总结。

    失败（provider 不可用 / 抛异常 / 空内容 / 无有效内容）返回 None —— 调用方据此
    保留旧总结、照常渲染消息，绝不因压缩失败而丢消息或阻塞回复。

    超长处理：先带上「你上次输出超了 N 字」重试一次，仍超长就硬截断到预算内，
    因此返回值的长度保证 ``<= target_chars``。
    """
    source = str(transcript or "").strip()
    budget = normalize_target_chars(target_chars)
    if not source:
        return None
    previous = str(previous_summary or "").strip()
    request = _build_summary_request(
        previous=previous, transcript=source, target_chars=budget
    )
    candidate = await _call_provider(provider, request, timeout)
    if candidate is None:
        return None
    if len(candidate) > budget:
        retry = _build_summary_request(
            previous=previous,
            transcript=source,
            target_chars=budget,
            overshoot=len(candidate),
        )
        retried = await _call_provider(provider, retry, timeout)
        if retried:
            candidate = retried
    candidate = truncate_to_budget(candidate, budget)
    if len(candidate) < MIN_SUMMARY_CHARS:
        return None
    return candidate


def build_record(
    *,
    queue_key: str,
    summary: str,
    covered_keys: Sequence[str],
    max_covered_message_id: int | None,
    covered_count: int,
    now: float | None = None,
) -> HistorySummary:
    """构造一条要落盘的总结记录（时间戳默认当前时间）。"""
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
    "DEFAULT_COMPACTION_RATIO",
    "DEFAULT_COMPACTION_TARGET_CHARS",
    "DEFAULT_COMPACTION_THRESHOLD",
    "FILE_PREFIX",
    "HISTORY_SUMMARY_DIR_NAME",
    "HISTORY_SUMMARY_INSTRUCTIONS",
    "MAX_COVERED_KEYS",
    "MIN_SUMMARY_CHARS",
    "HistoryCompactionPlan",
    "HistorySummary",
    "HistorySummaryStore",
    "build_record",
    "max_message_id",
    "merge_covered_keys",
    "normalize_ratio",
    "normalize_target_chars",
    "normalize_threshold",
    "plan_history_compaction",
    "safe_queue_stem",
    "summarize_history",
    "truncate_to_budget",
]
