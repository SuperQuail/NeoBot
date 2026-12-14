"""``api_key='@magpie'`` 标记的解析与校验。

面板把网关模型保存成**普通 OpenAI 兼容条目**：``model_name`` 原样是网关的 id，
``base_url=http://127.0.0.1:9983/v1``，``api_key=@magpie``。``@magpie`` 是标记不是
凭据 —— 真正发给网关的 Bearer 由这里换成 ``manager.gateway_key``。

**唯一放行点**（都在 :func:`resolve_gateway_credentials`）：

1. 标记必须是 ``@magpie``；
2. ``base_url`` 必须与会话管理的网关地址一致；
3. 该地址必须是本机回环（只认 127.0.0.0/8、localhost、::1）。

任一条不成立就抛 :class:`MagpieCredentialError`，**绝不把网关 Key 发出去**。
这样即便配置文件被改成指向外部地址，凭据也不会泄漏到那个地址。
"""

from __future__ import annotations

from ipaddress import ip_address
from urllib.parse import urlsplit

#: 标记值：``api_key`` 等于它时，凭据后才由网关管理器提供
MAGPIE_API_KEY_MARK = "@magpie"
#: 面板写入的默认网关地址（含 /v1）
MAGPIE_BASE_URL = "http://127.0.0.1:9983/v1"
#: 面板写入的供应商名（``provider``）；仅用于识别，不影响协议选择
MAGPIE_PROVIDER = "magpie"

#: 允许访问的主机名：只认本机回环
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_SENSITIVE_KEYS = frozenset(
    {"api_key", "apikey", "api-key", "base_url", "baseurl", "authorization"}
)


class MagpieCredentialError(ValueError):
    """``@magpie`` 标记无法安全解析。"""


def is_magpie_marker(value: object) -> bool:
    """``api_key`` 是否是 ``@magpie`` 标记（首尾空白忽略，大小写不敏感）。"""
    return isinstance(value, str) and value.strip().casefold() == MAGPIE_API_KEY_MARK


def is_loopback_url(url: object) -> bool:
    """URL 是否指向本机回环（scheme 为 http/https，且主机段是本机）。"""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        host = parts.hostname
    except ValueError:
        return False
    if not host:
        return False
    normalized = host.casefold()
    if normalized in _LOOPBACK_HOSTS:
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False


def normalize_url(url: str) -> str:
    """比较用的归一形式：去掉末尾斜杠（``/v1/`` 与 ``/v1`` 视为同一地址）。"""
    return str(url or "").strip().rstrip("/")


def resolve_gateway_credentials(
    *,
    api_key: object,
    base_url: object,
    gateway_url: str,
    gateway_key: str,
) -> tuple[str, str]:
    """把 ``@magpie`` 条目解析成真正的 (base_url, api_key)。

    返回的 base_url 一律取**会话管理的网关地址**，不取配置里写的地址 ——
    配置里的地址只在「与网关地址一致且是回环」时用来放行，绝不用于发请求。
    """
    if not is_magpie_marker(api_key):
        raise MagpieCredentialError("不是 @magpie 标记")

    gateway = normalize_url(gateway_url)
    configured = normalize_url(str(base_url or ""))

    if not is_loopback_url(gateway):
        raise MagpieCredentialError("magpie 网关地址不是本机回环地址，已拒绝使用凭据")
    if not configured:
        raise MagpieCredentialError("使用 @magpie 时必须填写网关地址")
    if configured != gateway:
        raise MagpieCredentialError(
            "@magpie 是本地网关标记，只能配合会话管理的网关地址使用"
        )
    if not gateway_key:
        raise MagpieCredentialError("magpie 网关尚未就绪，暂无可用的访问凭据")

    return gateway, gateway_key


def scrub_secrets(values: dict[str, object]) -> dict[str, object]:
    """日志/展示用：兜底抹掉凭据字段（不该出现在任何输出里）。"""
    return {
        key: ("***" if str(key).strip().casefold() in _SENSITIVE_KEYS and value else value)
        for key, value in values.items()
    }
