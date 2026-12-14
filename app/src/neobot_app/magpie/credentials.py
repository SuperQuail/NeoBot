"""``api_key='@magpie'`` 标记的解析与校验。

面板把网关模型保存成**普通 OpenAI 兼容条目**：``model_name`` 原样是网关的 id，
``base_url=http://127.0.0.1:9983/v1``，``api_key=@magpie``。``@magpie`` 是标记不是
凭据 —— 真正发给网关的 Bearer 由这里换成 ``manager.gateway_key``。

标记还可以带上**调用方名字**（``@magpie:<caller>``）：网关按调用方的网关钥匙分组
统计用量，:meth:`MagpieManager.caller_key` 从网关数据目录的 ``caller-keys.json``
里按名字取那把 enabled 的钥匙；取不到就回退默认网关 Key（并在 DEBUG 日志里说明，
绝不自动签发钥匙——读操作不得产生副作用）。

**唯一放行点**（都在 :func:`resolve_gateway_credentials`）：

1. 标记必须是 ``@magpie`` 或 ``@magpie:<caller>``；
2. ``base_url`` 必须与会话管理的网关地址一致；
3. 该地址必须是本机回环（只认 127.0.0.0/8、localhost、::1）。

任一条不成立就抛 :class:`MagpieCredentialError`，**绝不把网关 Key 发出去**。
这样即便配置文件被改成指向外部地址，凭据也不会泄漏到那个地址。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .entry import (
    MAGPIE_API_KEY_MARK,
    MAGPIE_BASE_URL,
    MAGPIE_CALLER_PREFIX,
    MAGPIE_PROVIDER,
    is_loopback_url,
    is_magpie_marker,
    magpie_caller,
)

__all__ = [
    "MAGPIE_API_KEY_MARK",
    "MAGPIE_BASE_URL",
    "MAGPIE_CALLER_PREFIX",
    "MAGPIE_PROVIDER",
    "MagpieCredentialError",
    "is_loopback_url",
    "is_magpie_marker",
    "magpie_caller",
    "normalize_url",
    "resolve_gateway_credentials",
    "scrub_secrets",
]

_SENSITIVE_KEYS = frozenset(
    {"api_key", "apikey", "api-key", "base_url", "baseurl", "authorization"}
)


class MagpieCredentialError(ValueError):
    """``@magpie`` 标记无法安全解析。"""


def normalize_url(url: str) -> str:
    """比较用的归一形式：去掉末尾斜杠（``/v1/`` 与 ``/v1`` 视为同一地址）。"""
    return str(url or "").strip().rstrip("/")


def _debug(message: str, **fields: Any) -> None:
    """DEBUG 留痕：跳过/回退绝不静默，但也不能让日志依赖拖垮凭据解析。"""
    try:
        from neobot_app.utils.logger import get_module_logger

        get_module_logger("magpie").debug(message, **fields)
    except Exception:  # noqa: BLE001 - 日志失败不得影响凭据解析
        pass


def _resolve_caller_token(
    caller: str,
    gateway_key: str,
    caller_key_lookup: Callable[[str], str] | None,
) -> tuple[str, str]:
    """``@magpie:<caller>`` -> (真正发给网关的 Bearer, 实际使用的调用方)。

    找不到同名 caller key（文件缺失、名字不存在、那把钥匙被停用）时回退默认网关
    Key，并留下 DEBUG 说明；不自动签发钥匙。
    """
    if not caller:
        return gateway_key, ""
    secret = ""
    if caller_key_lookup is not None:
        try:
            secret = str(caller_key_lookup(caller) or "").strip()
        except Exception as exc:  # noqa: BLE001 - 读钥匙失败只能回退，不能让调用方崩
            _debug(
                "读取 Magpie caller key 失败，回退默认网关 Key",
                caller=caller,
                error=f"{type(exc).__name__}: {exc}",
                fallback="gateway_key",
            )
            return gateway_key, ""
    if not secret:
        _debug(
            "Magpie 网关里没有同名 caller key，回退默认网关 Key",
            caller=caller,
            fallback="gateway_key",
        )
        return gateway_key, ""
    return secret, caller


def resolve_gateway_credentials(
    *,
    api_key: object,
    base_url: object,
    gateway_url: str,
    gateway_key: str,
    caller_key_lookup: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    """把 ``@magpie`` / ``@magpie:<caller>`` 条目解析成真正的 (base_url, api_key)。

    返回的 base_url 一律取**会话管理的网关地址**，不取配置里写的地址 ——
    配置里的地址只在「与网关地址一致且是回环」时用来放行，绝不用于发请求。

    ``api_key`` 标记里带调用方名字时（``@magpie:<caller>``），返回的 api_key 换成
    网关里同名 caller key 的密钥（由 ``caller_key_lookup`` 提供，通常是
    :meth:`MagpieManager.caller_key`），网关据此按调用方分组统计；取不到就回退
    ``gateway_key``。
    """
    caller = magpie_caller(api_key)
    if caller is None:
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

    token, _used_caller = _resolve_caller_token(caller, gateway_key, caller_key_lookup)
    return gateway, token


def scrub_secrets(values: dict[str, object]) -> dict[str, object]:
    """日志/展示用：兜底抹掉凭据字段（不该出现在任何输出里）。"""
    return {
        key: ("***" if str(key).strip().casefold() in _SENSITIVE_KEYS and value else value)
        for key, value in values.items()
    }
