from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import lru_cache
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

import httpx

from neobot_contracts.ports.logging import Logger, NullLogger

from neobot_chat.magpie_callers import MagpieCallerAuth
from neobot_chat.schema.exceptions import ProviderError
from neobot_chat.schema.types import ChatChunk, Message, ToolCall, ToolDefinition
from neobot_chat.providers.vision import raise_if_image_unsupported
from neobot_chat.reasoning_replay import REPLAY_NEVER

_RETRYABLE_HTTP_STATUSES = frozenset({500, 502, 503, 504})
_MODEL_RETRYABLE_STATUSES = _RETRYABLE_HTTP_STATUSES | {429}


@lru_cache(maxsize=4)
def _shared_ssl_context(*, trust_env: bool) -> ssl.SSLContext:
    """缓存 httpx 的 SSLContext，避免每次建客户端都重读证书（Windows 上约 1.5s）。"""
    return httpx.create_ssl_context(verify=True, cert=None, trust_env=trust_env)


def _httpx_verify_for_url(url: str, *, trust_env: bool) -> bool | ssl.SSLContext:
    scheme = urlsplit(url).scheme.casefold()
    if scheme == "http":
        return False
    return _shared_ssl_context(trust_env=trust_env)


def _is_transport_error(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


#: 4xx/5xx 响应体写进日志与异常文本时的截断长度（够看清上游报错原因，又不刷屏）。
_STATUS_ERROR_BODY_LIMIT = 500


def _response_body_snippet(response: httpx.Response, limit: int = _STATUS_ERROR_BODY_LIMIT) -> str:
    """错误响应体的单行摘要；读不出时返回空串（可观测性补强绝不能掩盖原始状态错误）。"""
    try:
        text = response.text
    except Exception:
        text = ""
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        return text[:limit] + "…（已截断）"
    return text


def _request_message_stats(request_kwargs: dict[str, Any]) -> dict[str, Any]:
    """从请求体里提取消息条数与重复 tool_call_id 数量（只用于错误日志定位）。"""
    payload = request_kwargs.get("json")
    if not isinstance(payload, dict):
        return {}
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return {}
    counts: dict[str, int] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or ():
            if isinstance(call, dict):
                call_id = str(call.get("id") or "")
                if call_id:
                    counts[call_id] = counts.get(call_id, 0) + 1
    return {
        "message_count": len(messages),
        "duplicate_tool_call_ids": sum(1 for count in counts.values() if count > 1),
    }


def _raise_status_error_with_body(
    response: httpx.Response,
    *,
    logger: Logger,
    request_kwargs: dict[str, Any],
) -> None:
    """非 2xx 响应：把响应体（截断）与消息统计写进日志和异常文本，再抛 HTTPStatusError。

    以前只 ``resp.raise_for_status()``，日志里只剩「400 Bad Request」，上游具体
    报错（如 ``Duplicate 'call_id'`` / 参数非法）只能靠外部网关日志反推。异常类型
    与原 ``raise_for_status()`` 一致（仍是 ``httpx.HTTPStatusError``），只附加可读的
    诊断信息。
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        body = _response_body_snippet(response)
        url = str(response.request.url) if response.request is not None else ""
        try:
            logger.warning(
                "模型接口返回错误响应",
                status_code=response.status_code,
                url=url,
                response_body=body,
                **_request_message_stats(request_kwargs),
            )
        except Exception:  # 日志失败不能掩盖原始状态错误
            pass
        message = f"{exc} | response_body={body}" if body else str(exc)
        raise httpx.HTTPStatusError(
            message, request=exc.request, response=exc.response
        ) from None


async def _raise_stream_status_error_with_body(
    response: httpx.Response,
    *,
    logger: Logger,
    request_kwargs: dict[str, Any],
) -> None:
    """流式响应的状态错误：读出错响应体后与 ``_raise_status_error_with_body`` 同样处理。"""
    try:
        response.raise_for_status()
        return
    except httpx.HTTPStatusError as exc:
        try:
            await response.aread()
        except Exception:
            pass
        body = _response_body_snippet(response)
        url = str(response.request.url) if response.request is not None else ""
        try:
            logger.warning(
                "模型接口返回错误响应",
                status_code=response.status_code,
                url=url,
                response_body=body,
                **_request_message_stats(request_kwargs),
            )
        except Exception:
            pass
        message = f"{exc} | response_body={body}" if body else str(exc)
        raise httpx.HTTPStatusError(
            message, request=exc.request, response=exc.response
        ) from None


def set_finish_reason(message: Message, finish_reason: object) -> None:
    """把 provider 的结束原因写进 extensions["finish_reason"]。

    编排器只能靠它区分「模型主动沉默」与「输出被长度上限截断」：没有这个字段时
    两者都是「正文为空且没有工具调用」，会被当成同一种情况静默结束。

    空值与非法类型不写入，避免产生空字符串这种伪信号。该字段只留在 extensions
    里，_serialize_messages 不会把它回灌给 API。
    """
    if not isinstance(finish_reason, str):
        return
    value = finish_reason.strip()
    if not value:
        return
    extensions = dict(message.get("extensions") or {})
    extensions["finish_reason"] = value
    message["extensions"] = extensions


def normalize_anthropic_stop_reason(stop_reason: object) -> str | None:
    """Anthropic 的 stop_reason 归一化为 OpenAI 语义（max_tokens -> length）。"""
    if not isinstance(stop_reason, str) or not stop_reason.strip():
        return None
    value = stop_reason.strip()
    if value == "max_tokens":
        return "length"
    return value


def tool_arguments_text(raw: object) -> str:
    """把工具参数归一化成「JSON 对象文本」的出口。

    空串/空白串表示「本次调用没有参数」：流式 provider 的无参工具会停在空累加器上
    （没有 input_json_delta），旧版本持久化的历史里也可能留着空串。统一归一化为
    {} 文本，否则模型/服务端会收到非法 JSON。其余字符串原样返回，非字符串值序列化。
    """
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        return raw if raw.strip() else "{}"
    try:
        return json.dumps(raw)
    except (TypeError, ValueError):
        return "{}"


def tool_arguments_object(
    raw: object,
    *,
    on_invalid: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """把出站历史里的工具参数还原成 Anthropic 需要的对象，**绝不抛异常**。

    区分三种情况，避免「一次坏数据让整段会话永久失败」：

    - 空串/空白串 = 无参数，返回 {}，不算错误、不回调；
    - 非法 JSON 或非对象 JSON = 损坏的历史/半包，退化为 {} 并调用
      on_invalid(raw, reason) 上报，调用方可以接 logger.warning 留痕；
    - 合法对象直接返回（不改写）。

    parse_tool_args 保持严格语义，供需要感知解析失败的场景使用。
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        if on_invalid is not None:
            on_invalid(repr(raw), f"arguments 不是字符串: {type(raw).__name__}")
        return {}
    text = raw.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        if on_invalid is not None:
            on_invalid(text, f"JSON 解析失败: {exc}")
        return {}
    if not isinstance(parsed, dict):
        if on_invalid is not None:
            on_invalid(text, f"参数不是 JSON 对象: {type(parsed).__name__}")
        return {}
    return parsed


def normalized_tool_calls(tool_calls: list[ToolCall]) -> list[ToolCall]:
    """返回把空/空白 arguments 归一化为 {} 的 tool_calls。

    只在确实需要修复时才复制，绝不改写调用方持有的历史消息对象；
    已是合法非空 arguments 的条目按原对象返回。
    """
    copied: list[ToolCall] | None = None
    for index, call in enumerate(tool_calls):
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        arguments = function.get("arguments")
        text = tool_arguments_text(arguments)
        if text == arguments:
            continue
        if copied is None:
            copied = list(tool_calls)
        copied[index] = cast(ToolCall, {**call, "function": {**function, "arguments": text}})
    return copied if copied is not None else tool_calls


def sanitize_tool_history(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """清理出站历史里的重复 / 孤立 / 未完成工具调用，返回 ``(清理后的消息, 丢弃条数)``。

    历史里一旦出现同一个 ``tool_call_id`` 被多条 assistant ``tool_calls`` / 多条
    ``tool`` 结果重复使用，或者调用与回执不成对，严格的上游（d1api / 2oneapi 等
    OpenAI 兼容端点、Anthropic）会直接 400（``Duplicate 'call_id'`` /
    ``tool calls and tool results do not match``）。这类脏数据可能已经写进在线
    会话库，不能只靠新代码不再写脏来救——请求出口必须兜底，保证发出去的请求合法：

    * 空 ``id`` 的 ``tool_calls`` 条目与空 ``tool_call_id`` 的 ``tool`` 消息丢弃；
    * 重复的 ``tool_calls[].id`` 只保留**首次出现**，后来的助手声明丢弃（因此变成
      空壳的 assistant 消息一并丢弃）；
    * 重复的 ``tool`` 结果（同一 id 已经配对过）或找不到对应调用的孤立 ``tool``
      结果丢弃（整段历史里一条调用都没有的合成片段保持原样，避免替调用方改历史）；
    * 整段历史里已有工具消息时，一直没有结果的 ``tool_call`` 从 assistant 消息里
      摘掉（没有正文且没有剩余调用的 assistant 消息整条丢弃）——否则上游仍会判定
      「tool calls and tool results do not match」。

    没有可清理项时返回原列表的浅拷贝，不改动任何消息；有改动时只复制被改的消息
    dict，绝不改写调用方持有的历史对象。
    """
    has_tool_messages = any(
        isinstance(message, dict) and str(message.get("role") or "") == "tool"
        for message in messages
    )
    seen: set[str] = set()
    pending: dict[str, int] = {}
    out: list[dict[str, Any] | None] = []
    dropped = 0

    def prune_unanswered() -> None:
        nonlocal dropped
        if not pending:
            return
        unanswered = set(pending)
        for index in set(pending.values()):
            message = out[index]
            if not isinstance(message, dict):
                continue
            calls = message.get("tool_calls")
            if not isinstance(calls, list):
                continue
            kept = [
                call
                for call in calls
                if not (
                    isinstance(call, dict)
                    and str(call.get("id") or "") in unanswered
                )
            ]
            removed = len(calls) - len(kept)
            if not removed:
                continue
            dropped += removed
            if kept:
                out[index] = {**message, "tool_calls": kept}
            elif str(message.get("content") or "").strip():
                out[index] = {key: value for key, value in message.items() if key != "tool_calls"}
            else:
                out[index] = None
                dropped += 1
        pending.clear()

    for message in messages:
        if not isinstance(message, dict):
            out.append(message)  # type: ignore[arg-type]
            continue
        role = str(message.get("role") or "")
        if role != "tool" and has_tool_messages:
            # 非 tool 消息意味着上一批工具回执已经结束：还没拿到结果的调用是未完成项。
            prune_unanswered()
        if role == "assistant" and isinstance(message.get("tool_calls"), list):
            calls = message["tool_calls"]
            if not calls:
                out.append(message)
                continue
            index = len(out)
            kept_calls: list[Any] = []
            for call in calls:
                call_id = str(call.get("id") or "") if isinstance(call, dict) else ""
                if not call_id or call_id in seen:
                    dropped += 1
                    continue
                seen.add(call_id)
                kept_calls.append(call)
            if kept_calls:
                out.append(
                    message
                    if len(kept_calls) == len(calls)
                    else {**message, "tool_calls": kept_calls}
                )
                for call in kept_calls:
                    if isinstance(call, dict):
                        pending[str(call.get("id") or "")] = index
            elif str(message.get("content") or "").strip():
                out.append({key: value for key, value in message.items() if key != "tool_calls"})
            else:
                out.append(None)
                dropped += 1
            continue
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if not call_id:
                dropped += 1
                continue
            if call_id in pending:
                pending.pop(call_id, None)
            elif seen and has_tool_messages:
                # 重复回执（已配对过）或历史里已有调用却找不到对应 tool_call 的
                # 孤立回执：丢弃。
                dropped += 1
                continue
            out.append(message)
            continue
        out.append(message)

    if has_tool_messages:
        prune_unanswered()
    if dropped == 0:
        return list(messages), 0
    return [message for message in out if isinstance(message, dict)], dropped


def apply_reasoning_effort(
    payload: dict[str, Any],
    effort: str | None,
    *,
    output_format: str = "openai",
) -> None:
    """把顶层推理强度叠进请求体；调用点在 _apply_payload_options 之后，故优先于 extra_body。

    格式只有两系：claude / anthropic 写 output_config.effort（Anthropic Messages API 只认这个
    位置），其余写 reasoning_effort。写 output_config 时必须合并已有键，不能整体覆盖——
    那里的 format 等键属于调用方的别的配置。

    显式值必须完全胜出：extra_body 可能带着另一种格式的同义键（例如 Anthropic 的
    reasoning_effort），不清理就会同时下发两套强度，严格端点会直接 400。
    """
    if not effort:
        return
    if str(output_format or "").strip().casefold() in {"claude", "anthropic"}:
        payload.pop("reasoning_effort", None)
        existing = payload.get("output_config")
        merged: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        merged["effort"] = effort
        payload["output_config"] = merged
        return
    payload["reasoning_effort"] = effort
    # 反向同理：显式选了 OpenAI 系，就不该再保留 extra_body 里的 output_config.effort
    existing = payload.get("output_config")
    if isinstance(existing, dict) and "effort" in existing:
        remaining = {name: value for name, value in existing.items() if name != "effort"}
        if remaining:
            payload["output_config"] = remaining
        else:
            payload.pop("output_config", None)


class Provider(Protocol):
    """LLM Provider 接口：统一的 chat / stream / close 方法"""

    @property
    def native_vision(self) -> bool: ...

    #: 历史思考（reasoning / thinking）的回放能力：``never`` / ``when_tools`` / ``always``。
    #: 由 provider 自己声明，回放方（Agno 适配层）按它决定要不要把思考塞回请求体，
    #: 见 :mod:`neobot_chat.reasoning_replay`。不声明即 ``never``。
    reasoning_replay_policy: str

    #: 单次调用生效的输出 token 上限（None = 由服务端决定）。
    #: 上层用它判定「这一轮是不是被输出上限截断」，因此必须反映当前真正生效的
    #: 路由（原生视觉回退包装器要如实透传，不能只在自己身上找不到就算了）。
    max_tokens: int | None

    async def chat(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Message: ...

    def stream(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> AsyncIterator[ChatChunk]: ...

    async def close(self) -> None: ...


class BaseHTTPProvider:
    """HTTP Provider 基类：管理 httpx 客户端生命周期"""

    #: 历史思考（reasoning / thinking）回放能力。默认 ``never``：不认 reasoning 输入
    #: 字段的端点（OpenAI 系）硬塞会 400，必须由子类显式声明能力才回放。
    reasoning_replay_policy: str = REPLAY_NEVER

    def __init__(
        self,
        api_key: str,
        base_url: str,
        timeout: float = 120.0,
        extra_headers: dict[str, str] | None = None,
        logger: Logger | None = None,
        native_vision: bool = False,
        use_system_proxy: bool = False,
    ):
        self.native_vision = native_vision
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.extra_headers = extra_headers or {}
        self._logger = logger or NullLogger()
        #: 是否跟随系统/环境变量代理（httpx trust_env）；默认 False = 直连
        self.use_system_proxy = bool(use_system_proxy)
        self._client: httpx.AsyncClient | None = None

    def _build_headers(self) -> dict[str, str]:
        """子类重写以提供特定的认证头"""
        return {"Content-Type": "application/json", **self.extra_headers}

    @staticmethod
    def _apply_payload_options(
        payload: dict[str, Any],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if extra_body:
            payload.update(extra_body)
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if top_p is not None:
            payload["top_p"] = top_p
        if frequency_penalty is not None:
            payload["frequency_penalty"] = frequency_penalty
        if presence_penalty is not None:
            payload["presence_penalty"] = presence_penalty
        return payload

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._build_headers(),
                timeout=httpx.Timeout(self.timeout, connect=10.0),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                trust_env=self.use_system_proxy,
                verify=_httpx_verify_for_url(
                    self.base_url, trust_env=self.use_system_proxy
                ),
                auth=MagpieCallerAuth(self.api_key),
            )
        return self._client

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        max_retries: int = 2,
        base_delay: float = 0.5,
        check_status: Callable[[httpx.Response], Awaitable[None]] | None = None,
        retry_rate_limit: bool = True,
        retry_empty_choices: bool = False,
        **kwargs: Any,
    ) -> Any:
        """请求 JSON，传输错误、可重试状态码及空候选共用尝试次数。"""
        retry_statuses = _MODEL_RETRYABLE_STATUSES if retry_rate_limit else _RETRYABLE_HTTP_STATUSES
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                resp = await self.client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt >= max_retries:
                    raise
                await asyncio.sleep(base_delay * (2**attempt))
                continue
            if (
                resp.status_code in retry_statuses
                and attempt < max_retries
            ):
                await asyncio.sleep(base_delay * (2**attempt))
                continue
            await raise_if_image_unsupported(resp)
            if check_status is not None:
                await check_status(resp)
            else:
                _raise_status_error_with_body(
                    resp, logger=self._logger, request_kwargs=kwargs
                )
            data = resp.json()
            if retry_empty_choices and isinstance(data, dict) and data.get("choices") == []:
                if attempt >= max_retries:
                    raise ProviderError("模型响应返回空 choices", provider=getattr(self, "model", ""))
                await asyncio.sleep(base_delay * (2**attempt))
                continue
            return data
        raise last_exc  # type: ignore[misc]

    async def _stream_with_retry(
        self,
        method: str,
        url: str,
        *,
        max_retries: int = 2,
        base_delay: float = 0.5,
        check_status: Callable[[httpx.Response], Awaitable[None]] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """仅在响应体首个字节到达前重试；

        一旦流开始，错误将直接向上传播而不重试。"""
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            started = False
            try:
                async with self.client.stream(method, url, **kwargs) as resp:
                    if (
                        resp.status_code in _MODEL_RETRYABLE_STATUSES
                        and attempt < max_retries
                    ):
                        await asyncio.sleep(base_delay * (2**attempt))
                        continue
                    await raise_if_image_unsupported(resp)
                    if check_status is not None:
                        await check_status(resp)
                    else:
                        await _raise_stream_status_error_with_body(
                            resp, logger=self._logger, request_kwargs=kwargs
                        )
                    async for line in resp.aiter_lines():
                        started = True
                        yield line
                    return
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if started:
                    raise
                if attempt >= max_retries:
                    raise
                await asyncio.sleep(base_delay * (2**attempt))
        raise last_exc  # type: ignore[misc]

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
