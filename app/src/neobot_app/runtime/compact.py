"""从 DSH compaction 借鉴的通用上下文压缩。

三个入口，**同一份压缩指令**（本模块的 ``COMPACT_INSTRUCTIONS``）：

- 私聊上下文超限：``compact_messages`` 把较早消息压成一条 user 检查点，保留最近消息；
- 档案（文档）压缩：``compact_archive_record`` / ``archive_compact_guide`` 用同一份结构化
  compact 指令生成压缩档；
- 跨管线重建的滚动历史回忆：``runtime/history_summary.py`` 只在本模块铺好的共享压缩链路
  （``compact_request_messages`` / ``request_compact``）上加一段 rolling 合并旧总结的说明，
  不维护第二套压缩提示词或第二份 ``provider.chat`` 调用代码。

检查点标记与 DSH 一致（<compacted-summary>），保留最近的 tool 配对。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

COMPACT_SYSTEM_PROMPT = "You compact conversation history for NeoBot."

COMPACT_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span of the "
    "conversation to free up context. Treat the captured context as established "
    "background and build on it without restating it. Continue the task directly from "
    "the messages that follow, without acknowledging this checkpoint."
)

COMPACT_MARKER_OPEN = "<compacted-summary>"
COMPACT_MARKER_CLOSE = "</compacted-summary>"

#: 与 DSH compaction-basic 相同的结构化 checkpoint 章节；空章节写 (none)。
COMPACT_INSTRUCTIONS = """You are now acting as a compaction engine for this AI chat assistant. Condense the content ABOVE into a structured checkpoint that lets another model resume the work with no loss of essential context.

Output EXACTLY the Markdown structure below: keep every section, in order. Use terse bullets, not prose paragraphs. Write "(none)" for an empty section — never drop a section.

## Primary Request and Intent
- [the user's original and evolving goals; quote verbatim where exact wording matters]

## Key Technical Concepts
- [topics, facts, preferences, names, dates, numbers, decisions]

## Files and Code
- [exact identifiers: keys, paths, commands, urls, values that matter]

## Errors and Fixes
- [error: how it was resolved, plus any related user feedback]

## Pending Jobs
- [explicitly requested work not yet completed]

## Current Work
- [precisely what was in progress at this checkpoint]

## Next Step
- [the single next action, directly in line with the most recent request, or "(none)"]

## Critical Context
- [decisions and their rationale, constraints, user preferences, open questions, data needed to continue]

Rules:
- Preserve exact identifiers, numbers, file paths, commands, error strings and syntax fragments.
- Never invent facts not present in the source.
- Keep the summary much shorter than the source.
"""


def strip_code_fence(text: str) -> str:
    """去掉模型爱加的 ```markdown 围栏（围栏内的正文原样保留）。"""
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


#: 送给模型的 user 消息骨架：``{preamble}``（可选上下文）+ ``{transcript}``（要压的内容）
#: + ``---`` + ``COMPACT_INSTRUCTIONS`` + ``{extra_rules}``（可选附加规则）。
#:
#: 顺序固定为「内容在前、指令在后」（与 DSH compaction 一致）：模型先看到原始材料，
#: 再看到要按什么结构输出。
_COMPACT_REQUEST_TEMPLATE = "{source}\n\n---\n{instructions}{rules}"


def compact_request_messages(
    *,
    transcript: str,
    preamble: str = "",
    extra_rules: str = "",
    system: str = COMPACT_SYSTEM_PROMPT,
) -> list[dict[str, str]]:
    """按共享的 ``COMPACT_INSTRUCTIONS`` 拼一次压缩请求。

    私聊 checkpoint、档案压缩与历史滚动总结都从这里取请求：压缩指令只有一份，
    改一处三处同时生效。``preamble`` 是放在待压内容**之前**的上下文（例如上一份
    历史总结、档案的表名/键/字数），``extra_rules`` 追加在指令**之后**（例如
    「整个输出必须 ≤ N 字」）。
    """
    chunk = str(transcript or "").strip()
    lead = str(preamble or "").strip()
    source = f"{lead}\n\n{chunk}" if lead and chunk else (lead or chunk)
    rules = str(extra_rules or "").strip()
    content = _COMPACT_REQUEST_TEMPLATE.format(
        source=source,
        instructions=COMPACT_INSTRUCTIONS,
        rules=f"\n\n{rules}" if rules else "",
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]


@dataclass(frozen=True)
class CompactOutcome:
    """一次共享压缩调用的结果：正文（成功才有）/ 上游异常 / 失败原因。"""

    text: str | None = None
    error: BaseException | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.text is not None


async def request_compact(
    provider: Any,
    *,
    transcript: str,
    preamble: str = "",
    extra_rules: str = "",
    system: str = COMPACT_SYSTEM_PROMPT,
    caller: str = "compact",
) -> CompactOutcome:
    """共享压缩调用：拼共享请求 → 调一次 provider → 去 code fence。

    **不设任何截止时间**：这里不套 ``asyncio.wait_for``，压缩能跑多久由模型 provider
    自己的 HTTP/SDK 超时决定（自己再造一个超时期限只会在模型正常推理时把压缩掐断）。
    ``CancelledError`` 属于 ``BaseException``，不在这里吞掉 —— 关停/取消要能立刻打断压缩。
    """
    if provider is None or not callable(getattr(provider, "chat", None)):
        return CompactOutcome(reason="provider unavailable")
    messages = compact_request_messages(
        transcript=transcript,
        preamble=preamble,
        extra_rules=extra_rules,
        system=system,
    )
    try:
        from neobot_chat.magpie_callers import magpie_caller

        with magpie_caller(caller):
            response = await provider.chat(messages)
    except Exception as exc:
        return CompactOutcome(error=exc, reason=f"{type(exc).__name__}: {exc}")
    if not isinstance(response, dict):
        return CompactOutcome(reason="malformed response")
    content = response.get("content")
    if not isinstance(content, str):
        return CompactOutcome(reason="empty response")
    return CompactOutcome(text=strip_code_fence(content))


def checkpoint_message(summary: str) -> dict[str, str]:
    """把摘要包成 DSH 风格的 user 检查点。"""
    text = str(summary or "").strip()
    return {
        "role": "user",
        "content": f"{COMPACT_PREAMBLE}\n\n{COMPACT_MARKER_OPEN}\n{text}\n{COMPACT_MARKER_CLOSE}",
    }


def _render_transcript(messages: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for message in messages:
        role = str(message.get("role") or "unknown")
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif content is None:
            text = ""
        else:
            text = json.dumps(content, ensure_ascii=False)
        if message.get("tool_calls"):
            calls = []
            for call in message.get("tool_calls") or []:
                fn = call.get("function") or {}
                calls.append(
                    f"{fn.get('name')}({str(fn.get('arguments') or '')[:2000]})"
                )
            text += "\n[tool_calls] " + "; ".join(calls)
        if len(text) > 4000:
            text = text[:4000] + "…"
        lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _tail_start(messages: list[dict[str, Any]], retain: int) -> int:
    """保留最近 retain 条，且不切断 assistant/tool 配对。"""
    start = max(0, len(messages) - max(1, retain))
    while start > 0 and messages[start].get("role") == "tool":
        start -= 1
    if start > 0 and messages[start].get("role") == "assistant" and messages[start].get("tool_calls"):
        return start
    return start


async def compact_messages(
    provider: Any,
    messages: list[dict[str, Any]],
    *,
    retain: int = 8,
) -> dict[str, Any] | None:
    """压缩较早消息；失败/不可压缩返回 None，不抛异常。

    **不设截止时间**：这里不套 ``asyncio.wait_for``，压缩能跑多久由模型 provider
    自己的超时决定（自己再造一个超时期限只会在模型正常推理时把压缩掐断）。
    """
    if provider is None or not callable(getattr(provider, "chat", None)):
        return None
    system_messages = [m for m in messages if m.get("role") == "system"]
    conversation = [m for m in messages if m.get("role") != "system"]
    start = _tail_start(conversation, retain)
    older = conversation[:start]
    if len(older) < 2:
        return None
    tail = conversation[start:]
    transcript = _render_transcript(older)
    if len(transcript.strip()) < 20:
        return None
    outcome = await request_compact(
        provider, transcript=transcript, preamble="Conversation to compact:"
    )
    summary = str(outcome.text or "").strip()
    if len(summary) < 20:
        return None
    if len(summary) >= len(transcript):
        # 没有真正缩短就放弃，避免下一次仍然超限。
        return None
    compacted = system_messages + [checkpoint_message(summary)] + tail
    return {
        "messages": compacted,
        "removed": len(older),
        "summary": summary,
        "checkpoint": checkpoint_message(summary)["content"],
    }


async def compact_all_messages(
    provider: Any,
    messages: list[dict[str, Any]],
    *,
    preamble: str = "Conversation to compact:",
) -> dict[str, Any] | None:
    """完整总结全部聊天消息，不保留原始上下文（只留 system 与一条检查点）。

    用于上下文阈值升级链的最后一级：丢弃 reasoning 后仍超过 60% 窗口时，
    把除 system 外的**全部**消息压成一条检查点消息。失败返回 ``None``（调用方
    保持原上下文，不丢消息）。与 :func:`compact_messages` 一样不设本地截止时间。
    """
    if provider is None or not callable(getattr(provider, "chat", None)):
        return None
    system_messages = [m for m in messages if m.get("role") == "system"]
    conversation = [m for m in messages if m.get("role") != "system"]
    if not conversation:
        return None
    transcript = _render_transcript(conversation)
    if len(transcript.strip()) < 20:
        return None
    outcome = await request_compact(
        provider,
        transcript=transcript,
        preamble=preamble,
    )
    summary = str(outcome.text or "").strip()
    if len(summary) < 20:
        return None
    checkpoint = checkpoint_message(summary)
    return {
        "messages": system_messages + [checkpoint],
        "removed": len(conversation),
        "summary": summary,
        "checkpoint": checkpoint["content"],
    }


def archive_compact_guide() -> str:
    """档案压缩复用同一份 compact 指令的结构与标记约定。"""
    return (
        "Compact the archive record below instead of rewriting it as free-form prose.\n"
        "The compressed record must follow the same structured checkpoint sections as "
        "the compaction engine:\n\n"
        f"{COMPACT_INSTRUCTIONS}\n"
        "For this archive, map the sections to durable archive facts; keep all section "
        "headings and write (none) when a section is empty.\n"
    )


async def compact_archive_record(
    provider: Any,
    text: str,
    *,
    target_chars: int,
    table_name: str = "",
    key: str = "",
) -> str | None:
    """用 compact 模板直接压缩一条档案；返回候选文本，失败返回 None。

    这是档案压缩的兜底/直写路径：不依赖工具调用，候选必须缩短且 <= target。
    与 :func:`compact_messages` 一样不设截止时间，由 provider 自己的超时兜底。
    """
    if provider is None or not callable(getattr(provider, "chat", None)):
        return None
    source = str(text or "").strip()
    target = int(target_chars or 0)
    if not source or target <= 0 or len(source) <= target:
        return None
    preamble = (
        f"Archive table: {table_name}\nArchive key: {key}\nSource chars: {len(source)}"
    )
    rules = (
        f"Target chars: {target}. Output ONLY the complete compressed archive record. "
        "Do not call tools, do not use code fences, and do not explain. Keep every durable "
        "fact (names, dates, numbers, preferences, decisions, unresolved items), merge "
        "duplicates and drop repetition; never invent facts. The output MUST be <= "
        f"{target} chars and shorter than the source. Map the sections above to durable "
        "archive facts; keep all section headings and write (none) when a section is empty."
    )
    outcome = await request_compact(
        provider,
        transcript=source,
        preamble=preamble,
        extra_rules=rules,
        system="You are the archive compaction engine for NeoBot.",
        caller="archive",
    )
    candidate = str(outcome.text or "").strip()
    min_chars = min(100, max(20, target // 10))
    if (
        not candidate
        or len(candidate) < min_chars
        or len(candidate) > target
        or len(candidate) >= len(source)
    ):
        return None
    return candidate
