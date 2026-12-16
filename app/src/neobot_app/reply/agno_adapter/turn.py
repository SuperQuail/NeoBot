"""跑一轮 Agno 工具循环，并把结果回填成编排器认识的消息 dict。

分工很清楚：

- **Agno 负责**：模型调用 → 解析 tool_calls → 执行工具 → 回填工具结果 → 再调用模型，
  直到模型不再要工具或命中工具轮数上限；还有**会话历史**——同一 ``session_id`` 上
  之前 run 的消息由 session（SQLite）承载，本轮只需要把新增的那几条喂进去。
- **编排器负责**：提示词、动态上下文、挂起/新消息、静默提醒、权限、发送副作用、
  取消语义、计费与调试记录——这些都在调用本模块之前或之后完成。

本模块只做「一次循环」和「消息形态转换」，不修改编排器状态，也不发消息。
"""

from __future__ import annotations

import json
from typing import Any

from neobot_chat.reasoning_replay import with_reasoning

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

    思考也要带回来（Agno 把它放在 ``message.reasoning_content``）：写进
    ``extensions["reasoning"]`` 这个**中立载体**，不改消息顶层的协议字段 ——
    内容里多一个 ``reasoning_content`` 键，OpenAI 兼容端点会直接判非法请求。
    下一轮 replays 不回放由 provider 能力声明决定（见 ``neobot_chat.reasoning_replay``）。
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
    extensions = _reasoning_extensions(message)
    if extensions:
        result["extensions"] = extensions
    return result


def _reasoning_extensions(message: Any) -> dict[str, Any]:
    """Agno 消息上的思考 → 编排器消息的中立载体（没有思考就没有 ``extensions``）。"""
    reasoning = getattr(message, "reasoning_content", None)
    redacted = getattr(message, "redacted_reasoning_content", None)
    if not isinstance(reasoning, str) or not reasoning:
        reasoning = None
    if not isinstance(redacted, str) or not redacted:
        redacted = None
    if reasoning is None and redacted is None:
        return {}
    return with_reasoning(None, text=reasoning, redacted=redacted)


def _new_entries(result: AgnoTurnResult, sent: list[Any] | None = None) -> list[dict]:
    """这次 run **新产出**的消息（assistant 正文 / tool_calls / 工具结果）。

    判据全部来自 ``run_output.messages`` 本身，不再按内容去猜「消费了多少历史」：

    * ``from_history`` 为真 —— Agno 从 session 回放的历史，编排器早就有；
    * 与本次下发的输入是同一个对象 —— 那是我们喂进去的增量，不是新产出。

    于是「新增」= 这次 run 自己生成的那几条，与历史长短、内容重复与否都无关。
    """
    sent_ids = {id(message) for message in (sent or ())}
    entries: list[dict] = []
    for message in result.messages:
        if getattr(message, "from_history", False):
            continue
        if id(message) in sent_ids:
            continue
        converted = _agno_result_to_dict(message)
        if converted["role"] == "assistant" and not converted.get("content") and not converted.get("tool_calls"):
            # Agno 有时会塞一条空 assistant 占位；编排器不需要它，留着只会污染历史
            continue
        entries.append(converted)
    return entries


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
    session_store: Any = None,
    system_prompt: str | None = None,
) -> AgnoTurnResult:
    """跑一轮 Agno 工具循环。

    参数：

    - ``messages``：**本轮新增**的消息（新用户消息、静默提醒、图片附录…），不含历史
      与 system 提示词，不会被修改。历史由 Agno 从 ``session_id`` 的 session 里读；
    - ``bridge``：已经把执行器包好的工具桥；
    - ``max_tool_turns``：单轮工具轮数上限（映射到 Agno 的 ``tool_call_limit``）；
    - ``model_timeout``：整轮超时（静默预算 / 单次回复上限），命中时抛
      :class:`AgnoTurnTimeout`；
    - ``cancel_requested``：无参回调，返回 True 时在本批工具结束后停止循环
      （工具里的 ``cancel`` 已经通过 ``event.state`` 生效，这里只是兜底不再继续花钱）；
    - ``model_caller``：可选的宿主模型调用钩子；
    - ``session_id`` / ``session_store``：会话标识与存储（见 ``session.py``）。store 能
      给出 db 时开启会话持久化：历史归 Agno，同一会话的 run 按 session 串行化；
    - ``system_prompt``：本轮 system 提示词（每轮都变，作为 Agent 的 system_message
      下发，不写进会话历史）。

    返回值里的 ``messages`` 是 Agno 的原始消息列表，``sent_messages`` 是本次下发的那几条，
    两者相减（并剔除 ``from_history``）就是本轮新产出的消息。
    """
    store = session_store
    if session_id and store is None:
        from .session import get_session_store

        store = get_session_store()
    db = store.db if (session_id and store is not None) else None
    if db is None:
        return await _run_turn(
            provider=provider,
            messages=messages,
            bridge=bridge,
            max_tool_turns=max_tool_turns,
            model_timeout=model_timeout,
            cancel_requested=cancel_requested,
            model_caller=model_caller,
            response_observer=response_observer,
            session_id=session_id,
            db=None,
            system_prompt=system_prompt,
            store=None,
        )
    # 同一会话的 run 串行化：两个并发 run 各自写一份 session 会互相覆盖（丢消息）。
    async with store.lock(session_id):
        return await _run_turn(
            provider=provider,
            messages=messages,
            bridge=bridge,
            max_tool_turns=max_tool_turns,
            model_timeout=model_timeout,
            cancel_requested=cancel_requested,
            model_caller=model_caller,
            response_observer=response_observer,
            session_id=session_id,
            db=db,
            system_prompt=system_prompt,
            store=store,
        )


async def _run_turn(
    *,
    provider: Any,
    messages: list[dict],
    bridge: AgnoToolBridge,
    max_tool_turns: int,
    model_timeout: float | None,
    cancel_requested: Any,
    model_caller: Any,
    response_observer: Any,
    session_id: str | None,
    db: Any,
    system_prompt: str | None,
    store: Any = None,
) -> AgnoTurnResult:
    """真正跑一次 run（调用方已按需持有会话锁）。"""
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
        db=db,
        system_prompt=system_prompt,
    )
    model.call_timeout = max(0.1, float(model_timeout)) if model_timeout is not None else None
    # 本轮下发的增量（不含历史）：run 结束后用它把「新产出」从 run_output.messages 里分出来
    sent_messages = [to_agno_message(message) for message in messages]
    # 超时只约束模型调用（在适配层内完成）：工具执行有自己的依赖超时与后置事件，
    # 不能被模型超时连带掐断。
    run = agent.arun(
        input=sent_messages,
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
    # 只统计本轮自己产出的消息：历史（from_history）与本轮输入（sent）都不算。
    sent_ids = {id(message) for message in sent_messages}
    own_messages = [
        message
        for message in agno_messages
        if not getattr(message, "from_history", False) and id(message) not in sent_ids
    ]
    # 本轮写进会话的可回放消息 = 下发的增量 + 本轮自己产出的消息；登记进 store 的
    # 进程内计数，供下一轮调用前的 maybe_trim_history 判断回放窗口是否快撞上限。
    if store is not None and session_id and db is not None:
        try:
            store.note_messages_added(session_id, len(sent_messages) + len(own_messages))
        except Exception:  # 计数只是优化，失败不影响返回
            pass
    return AgnoTurnResult(
        messages=agno_messages,
        sent_messages=sent_messages,
        raw_response=model.raw_response or {},
        tool_names=list(bridge.called_tools),
        tool_failures=_count_failures(own_messages),
        image_parts=[],
        usage=_last_usage(agno_messages),
        finish_reason=_last_finish_reason(agno_messages),
        cancelled=bool(cancel_requested()) if callable(cancel_requested) else False,
        model_calls=max(1, len([m for m in own_messages if getattr(m, "role", "") == "assistant"])),
    )


def collect_new_messages(result: AgnoTurnResult) -> list[dict]:
    """本轮新产出的消息（已转换成编排器 dict）；历史与本轮输入都不在里面。"""
    return _new_entries(result, getattr(result, "sent_messages", ()))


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
