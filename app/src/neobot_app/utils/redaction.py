"""日志与异常文本中的密钥/内部上下文脱敏。"""

from __future__ import annotations

import re

#: 常见密钥键名（key=value / key: value / JSON 字符串），支持带引号且含空格的完整值。
_SECRET_VALUE_RE = re.compile(
    r"(?i)(bearer\s+|"
    r"[\"']?(?:authorization|api[_-]?key|apikey|access[_-]?token|access[_-]?key|"
    r"auth[_-]?token|client[_-]?secret|private[_-]?key|"
    r"secret|token|passwd|password|credential|pwd)"
    r"[\"']?\s*[:=]\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|(?:bearer\s+)?[^\s,;\"']+)"
)
#: 没有键名的裸密钥形态（``sk-proj-...``）。
_BARE_SECRET_KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
#: URL 内嵌凭据：``https://user:password@host``。
#: scheme / 凭据段都限量词：无界 ``[a-z0-9+.-]*`` 在长串（如整条 SQL）上会灾难性回溯。
_URL_USERINFO_RE = re.compile(
    r"(?i)([a-z][a-z0-9+.-]{0,15}://)[^/\s:@]{1,256}:[^\s@]{1,256}@"
)
#: 内部委托上下文可能承载完整聊天内容，同样不能进入日志。
_INTERNAL_CONTEXT_RE = re.compile(
    r"(?i)([\"']?_delegate_context[\"']?\s*[:=]\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^,\s}\]]+)"
)


def scrub_secret_values(text: str) -> str:
    """把字符串里内嵌的常见密钥形态替换为占位符。"""
    if not isinstance(text, str):
        return text
    scrubbed = _SECRET_VALUE_RE.sub(lambda match: match.group(1) + "<redacted>", text)
    scrubbed = _BARE_SECRET_KEY_RE.sub("<redacted>", scrubbed)
    return _URL_USERINFO_RE.sub(r"\1<redacted>@", scrubbed)


def redacted_error_text(error: object, limit: int = 2048) -> str:
    """异常/数据库错误文本统一脱敏后再进日志。

    SQLAlchemy 等异常会附带绑定参数（可能含完整工具参数 JSON），不能原样落日志。
    """
    text = _INTERNAL_CONTEXT_RE.sub(
        lambda match: match.group(1) + "<redacted>", str(error)
    )
    text = scrub_secret_values(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"
