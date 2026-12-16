"""审查决策调用：有界工具循环 + 输出契约解析。

输入是分段提示词（基础规则 / 高风险范围 / 分级 / 工具指引 / 输出契约）+ 待审动作
JSON；模型可以用只读工具取证（有界次数、总超时沿用 ``review_timeout_seconds``），
最后只输出一个 JSON 决策对象。解析失败重试一次（追加格式提醒），仍失败由调用方按
``review_failure_mode`` 处理。

模型不支持 function calling（或宿主没有工具上下文）时，降级为一次性把
``sandbox_policy`` / ``resolve_path`` / ``list_dir`` 的确定性证据快照塞进 user 消息，
单轮输出决策 JSON。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from dataclasses import dataclass
from typing import Any

from neobot_app.agent_tools.review_tools import ReviewToolbox, tool_schemas

#: 审查失败（超时/异常/解析失败）时的回退策略
FAILURE_MODES = ("credential", "deny", "allow")

_ALLOW_WORDS = frozenset({"allow", "approved", "approve", "pass", "yes", "true", "ok"})
_DENY_WORDS = frozenset({"deny", "denied", "reject", "rejected", "no", "false", "block", "blocked"})
_RISK_LEVELS = frozenset({"low", "medium", "high"})
_CATEGORIES = frozenset(
    {"sandbox_escape", "host_exec", "destructive_delete", "credential_access", "other"}
)

#: 解析失败时的重试提醒（追加到对话里，不重复整个提示词）
FORMAT_REMINDER = (
    '上一次输出不符合契约。请只返回一个 JSON 对象，形如 '
    '{"decision":"allow|deny","risk":"low|medium|high",'
    '"category":"sandbox_escape|host_exec|destructive_delete|credential_access|other",'
    '"reason":"..."}；不要输出任何其它文字。低风险(risk=low)时必须 allow。'
)


@dataclass(frozen=True)
class ReviewSettings:
    """自动审查的运行时设置（来自 ``agent.tools`` 配置，都有保守的默认值）。"""

    tools_enabled: bool = True
    max_tool_calls: int = 5
    cache_ttl_seconds: float = 60.0
    failure_mode: str = "credential"
    cache_max_entries: int = 256

    def normalized(self) -> "ReviewSettings":
        mode = str(self.failure_mode or "credential").strip().lower()
        if mode not in FAILURE_MODES:
            mode = "credential"
        return ReviewSettings(
            tools_enabled=bool(self.tools_enabled),
            max_tool_calls=max(0, int(self.max_tool_calls or 0)),
            cache_ttl_seconds=max(0.0, float(self.cache_ttl_seconds or 0.0)),
            failure_mode=mode,
            cache_max_entries=max(16, int(self.cache_max_entries or 256)),
        )


@dataclass(frozen=True)
class ReviewResult:
    """一次审查的结果（decision 为空表示没有拿到有效契约输出）。"""

    decision: str = ""
    reason: str = ""
    risk: str = ""
    category: str = ""
    tool_calls: int = 0
    error: str = ""  # "" | "invalid" | "timeout" | "exception"
    detail: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def denied(self) -> bool:
        return self.decision == "deny"


def parse_contract(payload: Any) -> ReviewResult:
    """按输出契约解析模型返回的 JSON 对象。"""
    if not isinstance(payload, dict):
        return ReviewResult(error="invalid", detail="输出不是 JSON 对象")
    decision_raw = str(payload.get("decision") or "").strip().lower()
    reason = str(payload.get("reason") or "").strip()[:300]
    risk = str(payload.get("risk") or "").strip().lower()
    if risk not in _RISK_LEVELS:
        risk = ""
    category = str(payload.get("category") or "").strip().lower()
    if category not in _CATEGORIES:
        category = "other" if category else ""
    if decision_raw in _ALLOW_WORDS:
        decision = "allow"
    elif decision_raw in _DENY_WORDS:
        decision = "deny"
    else:
        return ReviewResult(error="invalid", detail=f"decision 无效: {decision_raw[:40]}")
    if decision == "deny" and risk == "low":
        # 防模型随手拒绝：低风险却拒绝视为无效输出（走重试/失败策略）
        return ReviewResult(
            decision="deny",
            reason=reason,
            risk=risk,
            category=category,
            error="invalid",
            detail="risk=low 却 decision=deny",
        )
    return ReviewResult(decision=decision, reason=reason, risk=risk, category=category)


def extract_json(text: str) -> dict[str, Any] | None:
    """从模型文本里抠出第一个能解析的 JSON 对象。"""
    body = str(text or "")
    start = body.find("{")
    end = body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(body[start : end + 1])
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _supports_tools(reviewer: Any) -> bool:
    """审查 provider 的 chat 是否能接收 ``tools`` 参数（function calling）。"""
    chat = getattr(reviewer, "chat", None)
    if chat is None:
        return False
    try:
        signature = inspect.signature(chat)
    except (TypeError, ValueError):
        return False
    for name, parameter in signature.parameters.items():
        if name == "tools":
            return True
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _tool_calls(response: Any) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        return []
    calls = response.get("tool_calls")
    if not isinstance(calls, list):
        return []
    normalized: list[dict[str, Any]] = []
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        normalized.append(
            {
                "id": str(call.get("id") or f"review_call_{index}"),
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": function.get("arguments") or "{}",
                },
            }
        )
    return normalized


def _content(response: Any) -> str:
    if isinstance(response, dict):
        return str(response.get("content") or "")
    if isinstance(response, str):
        return response
    return ""


async def _invoke(
    reviewer: Any, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, deadline: float
) -> Any:
    """调用审查 provider，单次调用不越过总超时。"""
    from neobot_chat.magpie_callers import magpie_caller

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError()
    chat = reviewer.chat
    kwargs = {"tools": tools} if tools is not None else {}
    with magpie_caller("review"):
        if inspect.iscoroutinefunction(chat):
            response = chat(messages, **kwargs)
        else:
            response = await asyncio.to_thread(chat, messages, **kwargs)
        if inspect.isawaitable(response):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            return await asyncio.wait_for(response, timeout=remaining)
    return response


async def run_review(
    reviewer: Any,
    *,
    system: str,
    user_payload: dict[str, Any],
    settings: ReviewSettings,
    toolbox: ReviewToolbox | None = None,
    params: Any = None,
    timeout: float = 30.0,
) -> ReviewResult:
    """跑一次审查：有界工具循环 → 输出契约解析 → 解析失败重试一次。"""
    budget = max(1.0, float(timeout or 30.0))
    deadline = time.monotonic() + budget
    tools_supported = (
        toolbox is not None and settings.tools_enabled and _supports_tools(reviewer)
    )
    payload = dict(user_payload)
    if toolbox is not None and not tools_supported:
        # 模型不支持工具 / 工具被关闭：一次性把确定性证据快照塞进 user 消息
        try:
            payload["review_evidence"] = toolbox.evidence_snapshot(params)
        except Exception as exc:  # 证据快照失败不该拖垮审查
            payload["review_evidence"] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    schemas = tool_schemas() if tools_supported else None
    tool_calls_used = 0
    content = ""
    try:
        iterations = settings.max_tool_calls + 2 if tools_supported else 1
        for _ in range(max(1, iterations)):
            available = (
                schemas
                if schemas is not None and toolbox is not None and toolbox.calls < settings.max_tool_calls
                else None
            )
            response = await _invoke(reviewer, messages, available, deadline)
            calls = _tool_calls(response)
            if not calls or toolbox is None or available is None:
                content = _content(response)
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": _content(response),
                    "tool_calls": calls,
                }
            )
            for call in calls:
                if toolbox.calls >= settings.max_tool_calls:
                    break
                result = toolbox.call(
                    call["function"]["name"], call["function"]["arguments"]
                )
                tool_calls_used += 1
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(result, ensure_ascii=False)[:4000],
                    }
                )
        else:  # pragma: no cover - 循环上限已由 iterations 控制
            content = ""

        result = parse_contract(extract_json(content))
        if result.error == "invalid":
            # 解析失败：追加格式提醒重试一次（不再给工具，逼模型直接输出 JSON）
            retry_messages = [
                *messages,
                {"role": "assistant", "content": content[:2000]},
                {"role": "user", "content": FORMAT_REMINDER},
            ]
            response = await _invoke(reviewer, retry_messages, None, deadline)
            retry = parse_contract(extract_json(_content(response)))
            if retry.error != "invalid":
                result = retry
            else:
                result = ReviewResult(
                    error="invalid",
                    detail=retry.detail or result.detail,
                    tool_calls=tool_calls_used,
                )
            return _with_calls(result, tool_calls_used)
        return _with_calls(result, tool_calls_used)
    except asyncio.TimeoutError:
        return ReviewResult(error="timeout", detail="审查超时", tool_calls=tool_calls_used)
    except Exception as exc:
        return ReviewResult(
            error="exception",
            detail=f"{type(exc).__name__}: {exc}"[:200],
            tool_calls=tool_calls_used,
        )


def _with_calls(result: ReviewResult, tool_calls: int) -> ReviewResult:
    if result.tool_calls == tool_calls:
        return result
    return ReviewResult(
        decision=result.decision,
        reason=result.reason,
        risk=result.risk,
        category=result.category,
        tool_calls=tool_calls,
        error=result.error,
        detail=result.detail,
    )


__all__ = [
    "FAILURE_MODES",
    "FORMAT_REMINDER",
    "ReviewResult",
    "ReviewSettings",
    "extract_json",
    "parse_contract",
    "run_review",
]
