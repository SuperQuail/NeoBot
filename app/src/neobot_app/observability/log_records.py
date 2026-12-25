"""共享的日志快照：先脱敏，再交给各出口；不携带活的异常或业务对象。"""

from __future__ import annotations

import json
import math
import re
import traceback
from datetime import datetime
from itertools import islice
from typing import Any

from .log_exceptions import safe_rich_trace

REDACTED = "***REDACTED***"
#: 单条日志消息的字符上限。SQL 回显（aiosqlite 打印整条 INSERT 与参数）、内嵌 JSON 会把
#: 一行放大到 MB 级；脱敏、序列化与落盘都在事件循环线程里同步执行，一条 20 万字符以上的
#: 消息就能卡住循环数十秒。先截断到上限再脱敏，超长部分只留前缀与省略长度。
MAX_MESSAGE_CHARS = 8000
#: 字段单个字符串值的上限（一条日志可带多个字段，与消息分开计量）。
MAX_FIELD_TEXT_CHARS = 4000
#: 异常堆栈文本的上限：异常消息本身可能内嵌 MB 级响应体，格式化后再截断。
MAX_TRACEBACK_CHARS = 32000
_TRUNCATED_TEMPLATE = "…<truncated {count} chars>"
#: 正则里的量词上限：无界字符类（如 ``[a-z0-9+.-]*``）在长串上会灾难性回溯。
#: URL scheme 最长为 16 字符（如 chrome-extension）；凭据部分各留 256 字符余量。
_SCHEME_MAX_TRAILING = 15
_USERINFO_MAX_CHARS = 256

_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]{0,64}"
        r"(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|password|"
        r"passwd|pwd|secret|credential|authorization)"
        r"\s*[=:]\s*(?:(?:bearer|token)\s+)?[^\s,;\"']+"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:password|passwd|pwd|secret|token|api[_-]?key)"
        r"(?:\s+is)?\s*[=:]?\s+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{6,}"
    ),
    re.compile(
        rf"(?i)([a-z][a-z0-9+.-]{{0,{_SCHEME_MAX_TRAILING}}}://)"
        rf"[^/\s:@]{{1,{_USERINFO_MAX_CHARS}}}:[^\s@]{{1,{_USERINFO_MAX_CHARS}}}@"
    ),
)
_SECRET_FIELD = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token|password|passwd|pwd|secret|"
    r"credential|authorization|cookie|set-cookie)$"
)
_NORMALIZED = object()


def redact_sensitive(text: str) -> str:
    for pattern in _PATTERNS:
        replacement = rf"\1{REDACTED}@" if pattern is _PATTERNS[-1] else REDACTED
        text = pattern.sub(replacement, text)
    return text


def _truncate(text: str, limit: int) -> str:
    """超长文本只保留前 ``limit`` 个字符，并标注被省略的长度。"""
    if len(text) <= limit:
        return text
    return text[:limit] + _TRUNCATED_TEMPLATE.format(count=len(text) - limit)


def _bounded_redact(text: str, limit: int) -> str:
    """先截断再脱敏：脱敏正则只跑在有界长度上，长 SQL/JSON 不再拖住事件循环。"""
    return redact_sensitive(_truncate(text, limit))


def _text(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def safe_fields(value: Any, *, depth: int = 0) -> Any:
    """复制为有界、JSON 可序列化的值；支持嵌套密钥和循环容器。"""
    if depth > 6:
        return "<max depth>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        result = {}
        for key, item in islice(value.items(), 100):
            key = _bounded_redact(_text(key), 200)
            result[key] = REDACTED if _SECRET_FIELD.search(key) else safe_fields(item, depth=depth + 1)
        if len(value) > 100:
            result["<truncated>"] = len(value) - 100
        return result
    if isinstance(value, (list, tuple)):
        items = [safe_fields(item, depth=depth + 1) for item in value[:100]]
        if len(value) > 100:
            items.append(f"<{len(value) - 100} more items>")
        return items
    return _bounded_redact(_text(value), MAX_FIELD_TEXT_CHARS)


def _safe_exception(exc: Any) -> dict[str, str] | None:
    if not exc:
        return None
    exc_type, exc_value, exc_tb = exc
    if not exc_type:
        return None
    summary = traceback.TracebackException(exc_type, exc_value, exc_tb, lookup_lines=False, capture_locals=False)

    def strip_source(item: traceback.TracebackException) -> None:
        # 不读取源码和 locals：异常字符串以外的源码常量也可能是凭据。
        item.stack = traceback.StackSummary.from_list(
            [(frame.filename, frame.lineno, frame.name, "") for frame in item.stack]
        )
        # SyntaxError 另存一份源码，不在 stack 中；编译插件时同样不能输出。
        if hasattr(item, "text"):
            item.text = None
        for child in (item.__cause__, item.__context__, *(item.exceptions or ())):
            if child is not None:
                strip_source(child)

    strip_source(summary)
    return {
        "type": redact_sensitive(exc_type.__name__),
        "message": _bounded_redact(_text(exc_value), MAX_MESSAGE_CHARS),
        "traceback": _bounded_redact("".join(summary.format()), MAX_TRACEBACK_CHARS).rstrip(),
    }


def normalize_record(record: dict[str, Any]) -> bool:
    """每条 Loguru record 只处理一次，所有 sink 都使用同一份安全快照。"""
    extra = record.setdefault("extra", {})
    if extra.get("_neobot_normalized") is _NORMALIZED:
        return True
    fields = safe_fields(
        {key: value for key, value in extra.items() if not key.startswith("_") and key != "module_name"}
    )
    source = extra.get("_neobot_source", {})
    exception = _safe_exception(record.get("exception"))
    rich_trace = safe_rich_trace(record.get("exception"), redact_sensitive)
    module = _bounded_redact(_text(extra.get("module_name") or record.get("name") or "root"), 200)
    extra.clear()
    extra.update(
        module_name=module,
        _neobot_normalized=_NORMALIZED,
        _neobot_fields=fields,
        _neobot_exception=exception,
        _neobot_rich_trace=rich_trace,
        _neobot_source=safe_fields(source),
    )
    record["message"] = _bounded_redact(str(record["message"]), MAX_MESSAGE_CHARS)
    # 不让下游 formatter/Rich 再次渲染原始 traceback；异常数据已独立保留。
    record["exception"] = None
    return True


def record_payload(record: Any) -> dict[str, Any]:
    extra = record["extra"]
    source = extra.get("_neobot_source") or {}
    when = record["time"]
    if isinstance(when, datetime):
        timestamp = when.timestamp()
    else:
        try:
            timestamp = datetime.fromisoformat(str(when)).timestamp()
        except ValueError:
            timestamp = 0.0
    return {
        "message": _bounded_redact(str(record["message"]), MAX_MESSAGE_CHARS),
        "level": record["level"].name,
        "time": str(when),
        "timestamp": timestamp,
        "module": str(extra.get("module_name", "root")),
        "file": source.get("file", record["file"].name),
        "line": source.get("line", record["line"]),
        "function": source.get("function", record["function"]),
        "fields": safe_fields(extra.get("_neobot_fields", {})),
        "exception": dict(extra["_neobot_exception"]) if extra.get("_neobot_exception") else None,
    }


def fields_text(fields: dict[str, Any]) -> str:
    return " ".join(
        f"{key}={json.dumps(value, ensure_ascii=False, separators=(',', ':'))}" for key, value in fields.items()
    )


def plain_record(payload: dict[str, Any]) -> str:
    text = f"{payload['time']} | {payload['level']:<8} | {payload['module']} | {payload['message']}"
    if payload["fields"]:
        text += " | " + fields_text(payload["fields"])
    if payload["exception"]:
        text += "\n" + payload["exception"]["traceback"]
    return text
