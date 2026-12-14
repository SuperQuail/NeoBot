"""「是不是 Magpie 条目」的唯一真相源。

历史上有三套判据各说各话：

* 配置加载只看 ``provider == "magpie"``；
* 多模态路由看 ``base_url`` 前缀 + ``provider``；
* 面板自己看 ``provider`` 或 ``api_key``。

判据不统一时，运行期行为与清理/展示规则会错位：A 判据认为无意义的字段，B 判据
仍在用。因此**任何**要判断「这个模型条目是否由本机 Magpie 网关托管」的地方
（配置加载、多模态路由、计费跳过、面板模型视图）都必须调用 :func:`is_magpie_entry`。

三条判据，任一成立即算 Magpie 条目：

1. ``provider`` / ``provider_name`` 归一后等于 ``magpie``；
2. ``api_key`` 是 ``@magpie`` 或 ``@magpie:<caller>`` 标记（:func:`is_magpie_marker`）；
3. ``base_url`` 是本机回环上的 Magpie 网关地址（回环主机 + 网关端口）。
"""

from __future__ import annotations

from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

#: 面板写入的供应商名（``provider``）；仅用于识别，不影响协议选择
MAGPIE_PROVIDER = "magpie"
#: 标记值：``api_key`` 等于它时，凭据由网关管理器提供
MAGPIE_API_KEY_MARK = "@magpie"
#: 带调用方名字的标记前缀：``@magpie:<caller>`` 解析到网关里同名 caller key
MAGPIE_CALLER_PREFIX = f"{MAGPIE_API_KEY_MARK}:"
#: 面板写入的默认网关地址（含 /v1）
MAGPIE_BASE_URL = "http://127.0.0.1:9983/v1"
#: 网关回环端口（``MAGPIE_BASE_URL`` 的端口）
MAGPIE_GATEWAY_PORT = 9983

#: 允许访问的主机名：只认本机回环
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_provider(value: object) -> str:
    """供应商名归一：去空白、大小写折叠（``Magpie`` / `` MAGPIE `` 都是 magpie）。"""
    return str(value or "").strip().casefold()


def is_magpie_provider_name(value: object) -> bool:
    """供应商名是否就是 Magpie。"""
    return normalize_provider(value) == MAGPIE_PROVIDER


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


def is_magpie_base_url(url: object) -> bool:
    """URL 是否是本机 Magpie 网关地址（回环主机 + 网关端口；端口缺省视为非网关）。"""
    if not is_loopback_url(url):
        return False
    try:
        parts = urlsplit(str(url).strip())
        port = parts.port
    except ValueError:
        return False
    return port == MAGPIE_GATEWAY_PORT


def magpie_caller(value: object) -> str | None:
    """解析 ``@magpie`` / ``@magpie:<caller>`` 标记。

    返回 ``None`` = 不是标记；空串 = 朴素 ``@magpie``（不指定调用方）；
    其余 = 标记里写的调用方名字（已去首尾空白，保留原大小写）。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.casefold() == MAGPIE_API_KEY_MARK:
        return ""
    if text[: len(MAGPIE_CALLER_PREFIX)].casefold() == MAGPIE_CALLER_PREFIX:
        return text[len(MAGPIE_CALLER_PREFIX) :].strip()
    return None


def is_magpie_marker(value: object) -> bool:
    """``api_key`` 是否是 ``@magpie`` 或 ``@magpie:<caller>`` 标记。"""
    return magpie_caller(value) is not None


def _field(source: Any, *names: str) -> str:
    """从 dict 或任意对象上取第一个非空字段（只看字符串）。"""
    if source is None:
        return ""
    if isinstance(source, str):
        return ""
    for name in names:
        if isinstance(source, dict):
            value = source.get(name)
        else:
            value = getattr(source, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def is_magpie_entry(
    entry: Any = None,
    *,
    provider: object = None,
    base_url: object = None,
    api_key: object = None,
) -> bool:
    """模型条目（配置项 / 注册模型 / dict）是否由本机 Magpie 网关托管。

    ``provider`` / ``base_url`` / ``api_key`` 三个显式参数用于补齐条目自身没有
    携带的字段（例如配置条目没有 ``base_url``，凭据在平台环境变量里）：条目上的
    值与显式传入的值任一命中即算 Magpie。三条判据见模块文档。
    """
    providers = (
        _field(entry, "provider", "provider_name", "platform", "registered_key"),
        provider,
    )
    urls = (_field(entry, "base_url", "baseUrl"), base_url)
    keys = (_field(entry, "api_key", "apiKey"), api_key)
    if any(is_magpie_provider_name(item) for item in providers):
        return True
    if any(is_magpie_marker(item) for item in keys):
        return True
    return any(is_magpie_base_url(item) for item in urls)


def _provider_wrappers(provider: Any) -> list[Any]:
    """展开 provider 包装层（原生视觉回退包装器），内层才是真正发请求的实例。"""
    chain: list[Any] = []
    current = provider
    for _ in range(4):
        if current is None or any(current is item for item in chain):
            break
        chain.append(current)
        inner = getattr(current, "_primary", None)
        if inner is None:
            break
        current = inner
    return chain


def is_magpie_provider(provider: Any) -> bool:
    """运行时 provider 实例是否指向 Magpie 网关。

    provider 可能是原生视觉回退包装器：外层未必代理 ``base_url``，而真正发请求的
    是内层实例，所以逐个展开包装层判断。
    """
    return any(is_magpie_entry(item) for item in _provider_wrappers(provider))
