"""跑一轮 Agno 工具循环，并把结果回填成编排器认识的消息 dict。

分工很清楚：

- **Agno 负责**：模型调用 → 解析 tool_calls → 执行工具 → 回填工具结果 → 再调用模型，
  直到模型不再要工具或命中工具轮数上限。
- **编排器负责**：提示词、动态上下文、挂起/新消息、静默提醒、权限、发送副作用、
  取消语义、计费与调试记录——这些都在调用本模块之前或之后完成。

本模块只做「一次循环」和「消息形态转换」，不修改编排器状态，也不发消息。
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from .events import AgnoTurnResult, AgnoTurnTimeout
from .model import AgnoNeoBotModel, disable_agno_telemetry, to_agno_message
from .tools import AgnoToolBridge, build_agno_agent

#: 编排器自己的旁路字段：Agno 不认识，也不应该外传
_INTERNAL_MESSAGE_KEYS = frozenset({"extensions"})

#: 渲染出「工具连续失败」软提示的阈值（与旧循环一致）
_TOOL_FAILURE_HINT_AFTER = 3


def _agno_result_to_dict(message: Any) -> dict:
    """Agno 的 assistant / tool 结果消息 → 编排器 dict。

    编排器的消息列表同时是下一次 provider 请求的入参，所以这里必须还原成
    OpenAI 兼容形态：assistant 带 tool_calls（arguments 为字符串），tool 带
    tool_call_id。工具名一并带上，便于调试与历史重建。
    """
    role = str(getattr(message, "role", "") or "assistant")
    content = getattr(message, "content", None)
    text = "" if content is None else (content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
    if role == "tool":
        result: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": str(getattr(message, "tool_call_id", "") or ""),
            "content": text,
        }
        name = getattr(message, "tool_name", None)
        if name:
            result["name"] = str(name)
        if getattr(message, "tool_call_error", False):
            result["extensions"] = {"tool_error": True}
        return result
    result = {"role": role, "content": text}
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        normalized: list[dict[str, Any]] = []
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False)
            normalized.append(
                {
                    "id": str(call.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(function.get("name") or ""),
                        "arguments": arguments or "{}",
                    },
                }
            )
        if normalized:
            result["tool_calls"] = normalized
    return result


def _consumed_prefix_length(original: list[dict], messages: list[Any]) -> int:
    """算出编排器消息列表里有多少条历史已经被这次 Agno 调用「消费」掉。

    Agno 会基于传入的消息累积生成自己的 assistant/tool 消息，最终列表 = 前缀 +
    新增。系统提示与上下文块会被 Agno 拆进 system / user，所以这里按「内容序列
    在 Agno 侧消息里的最长匹配前缀」来算，而不是按角色数量硬套。
    """
    if not original:
        return 0
    agno_texts: list[str] = []
    for message in messages:
        content = getattr(message, "content", None)
        if isinstance(content, str):
            agno_texts.append(content)
        elif content is not None:
            agno_texts.append(json.dumps(content, ensure_ascii=False))
    # 两条消息内容可能相同（连续的空正文），按多重集合贪心匹配即可
    remaining = Counter(agno_texts)
    consumed = 0
    for message in original:
        content = message.get("content")
        if isinstance(content, str):
            probe = content
        elif content is None:
            probe = ""
        else:
            probe = json.dumps(content, ensure_ascii=False)
        if not remaining.get(probe):
            break
        remaining[probe] -= 1
        consumed += 1
    return consumed


def _new_entries(original: list[dict], messages: list[Any]) -> list[dict]:
    """这次 run 新增的消息（assistant 正文 / tool_calls / 工具结果）。"""
    consumed = _consumed_prefix_length(original, messages)
    tail = list(messages[consumed:])
    result: list[dict] = []
    for message in tail:
        converted = _agno_result_to_dict(message)
        if converted["role"] == "assistant" and not converted.get("content") and not converted.get("tool_calls"):
            # Agno 有时会塞一条空 assistant 占位；编排器不需要它，留着只会污染历史
            continue
        result.append(converted)
    return result


def _failure_hint(name: str, failures: int) -> str:
    """与旧循环一致的「连续失败」软提示（只提示，不改语义）。"""
    return (
        f"\n[系统提示] 工具 {name} 已连续失败 {failures} 次。"
        "继续重试同一个调用大概率无效，请换参数、换工具，或先确认环境/权限再决定是否继续。"
    )


async def run_agno_turn(
    *,
    provider: Any,
    messages: list[dict],
    bridge: AgnoToolBridge,
    max_tool_turns: int,
    model_timeout: float | None = None,
    cancel_requested: Any = None,
    model_caller: Any = None,
    response_observer: Any = None,
    session_id: str | None = None,
) -> AgnoTurnResult:
    """跑一轮 Agno 工具循环。

    参数：

    - ``messages``：本轮完整入参（system + 动态上下文 + 历史 + 提醒块），不会被修改；
    - ``bridge``：已经把执行器包好的工具桥；
    - ``max_tool_turns``：单轮工具轮数上限（映射到 Agno 的 ``tool_call_limit``）；
    - ``model_timeout``：整轮超时（静默预算 / 单次回复上限），命中时抛
      :class:`AgnoTurnTimeout`；
    - ``cancel_requested``：无参回调，返回 True 时在本批工具结束后停止循环
      （工具里的 ``cancel`` 已经通过 ``event.state`` 生效，这里只是兜底不再继续花钱）；
    - ``model_caller``：可选的宿主模型调用钩子。

    返回值里的 ``messages`` 是 Agno 的原始消息列表，供调用方做前缀比对。
    """
    import asyncio

    disable_agno_telemetry()
    model = AgnoNeoBotModel(id=_model_id(provider), name=_model_name(provider), provider_adapter=provider)
    # 工具带 stop_after_tool_call：Agno 跑完「一次模型调用 + 这一批工具」就交还
    # 编排器，由它注入新消息、图片与静默提醒后再发起下一次模型调用。
    toolkit = bridge.toolkit()

    model.tool_bridge = bridge
    model.single_request = max_tool_turns == 1
    model.response_observer = response_observer
    model.model_caller = model_caller

    agent = build_agno_agent(
        model=model,
        tools=[toolkit],
        max_tool_turns=max_tool_turns,
        agent_id=f"neobot-{_model_id(provider)}",
    )
    model.call_timeout = max(0.1, float(model_timeout)) if model_timeout is not None else None
    # 超时只约束模型调用（在适配层内完成）：工具执行有自己的依赖超时与后置事件，
    # 不能被模型超时连带掐断。
    run = agent.arun(
        input=[to_agno_message(message) for message in messages],
        stream=False,
        **({"session_id": session_id} if session_id else {}),
    )
    try:
        run_output = await run
    except asyncio.TimeoutError as exc:  # 由编排器决定是沉默取消还是普通超时
        raise AgnoTurnTimeout("model", "agno run timed out") from exc

    # 工具层要求中断本轮（例如语音策略拦截）时，Agno 会把异常当工具失败，这里原样上抛。
    if getattr(bridge, "fatal_error", None) is not None:
        raise bridge.fatal_error

    if isinstance(model.last_error, TimeoutError):
        raise AgnoTurnTimeout("model", "provider timed out") from model.last_error
    if model.last_error is not None:
        # Agno 可能把 provider 异常吞成空结果；编排器依赖它做错误收尾。
        raise model.last_error

    # ── 审批：Agno 让 run 停在 requires_confirmation，这里消费 RunRequirement ──
    resolver = getattr(bridge, "approval_resolver", None)
    pauses = 0
    #: 已经问过的 tool_call：Agno 续跑后会为同一个调用再挂一条新 requirement，
    #: 只看 needs_confirmation 会把它当作「另一个待审工具」重复审批并重复执行。
    decided: set[str] = set()
    rejected = False
    while getattr(run_output, "is_paused", False) and pauses < 3:
        pending = [
            item
            for item in (getattr(run_output, "requirements", None) or [])
            if getattr(item, "needs_confirmation", False)
            and str(getattr(getattr(item, "tool_execution", None), "tool_call_id", "") or "") not in decided
        ]
        if not pending:
            break
        for requirement in pending:
            execution = getattr(requirement, "tool_execution", None)
            name = str(getattr(execution, "tool_name", "") or "")
            args = getattr(execution, "tool_args", None) or {}
            call_id = str(getattr(execution, "tool_call_id", "") or "")
            if call_id:
                decided.add(call_id)
            if resolver is None:
                requirement.reject(note=f"工具 {name} 需要人工确认，但未配置审批回调")
                rejected = True
                continue
            try:
                approved, reason = await resolver(name, dict(args) if isinstance(args, dict) else {})
            except Exception as exc:
                # 审批回调本身出错（人工确认超时/通道断线）必须按「拒绝」收场：
                # 让异常穿透会中断整轮 run，模型拿不到任何回执，也无法改走别的路。
                approved, reason = False, (
                    f"工具 {name} 的审批未能完成（{type(exc).__name__}: {exc}），已按拒绝处理"
                )
            if approved:
                requirement.confirm()
            else:
                requirement.reject(note=reason or f"工具 {name} 未获批准")
                rejected = True
        run_output = await agent.acontinue_run(
            run_response=run_output, requirements=pending, stream=False
        )
        pauses += 1
        if getattr(bridge, "fatal_error", None) is not None:
            raise bridge.fatal_error
        if rejected:
            # 有一条被拒就算这批的结论：继续续跑只会让 Agno 为下一个调用再挂一条
            # 待审 requirement（不加 await 地反复请求模型），拒绝的理由也到不了模型。
            break
    agno_messages = list(getattr(run_output, "messages", None) or [])
    return AgnoTurnResult(
        messages=agno_messages,
        raw_response=model.raw_response or {},
        tool_names=list(bridge.called_tools),
        tool_failures=_count_failures(agno_messages),
        image_parts=[],
        usage=_last_usage(agno_messages),
        finish_reason=_last_finish_reason(agno_messages),
        cancelled=bool(cancel_requested()) if callable(cancel_requested) else False,
        model_calls=max(1, len([m for m in agno_messages if getattr(m, "role", "") == "assistant"])),
    )


def collect_new_messages(result: AgnoTurnResult, original: list[dict]) -> list[dict]:
    """把这次 run 新增的消息取出来（已转换成编排器 dict）。"""
    return _new_entries(original, result.messages)


def collect_images(result: AgnoTurnResult) -> list[dict]:
    return list(result.image_parts)


def failure_hint(name: str, failures: int) -> str:
    """工具连续失败提示（对外暴露给编排器复用）。"""
    return _failure_hint(name, failures) if failures >= _TOOL_FAILURE_HINT_AFTER else ""


def failure_threshold() -> int:
    return _TOOL_FAILURE_HINT_AFTER


def _model_id(provider: Any) -> str:
    model = getattr(provider, "model", None)
    return str(model) if model else "neobot"


def _model_name(provider: Any) -> str:
    registered = getattr(provider, "registered_key", None)
    if registered:
        return str(registered)
    return str(getattr(provider, "name", "") or _model_id(provider))


def _count_failures(messages: list[Any]) -> int:
    return sum(1 for message in messages if getattr(message, "tool_call_error", False))


def _last_usage(messages: list[Any]) -> dict[str, Any] | None:
    for message in reversed(messages):
        metrics = getattr(message, "metrics", None)
        if metrics is None:
            continue
        input_tokens = int(getattr(metrics, "input_tokens", 0) or 0)
        output_tokens = int(getattr(metrics, "output_tokens", 0) or 0)
        if not input_tokens and not output_tokens:
            continue
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_hit_tokens": int(getattr(metrics, "cache_read_tokens", 0) or 0),
            "cache_miss_tokens": int(getattr(metrics, "cache_write_tokens", 0) or 0),
        }
    return None


def _last_finish_reason(messages: list[Any]) -> str | None:
    return None
