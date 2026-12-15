"""magpie 本地网关的模型目录读取。

magpie（https://github.com/yetone/magpie）在本机起一个网关，对外只暴露 OpenAI
兼容的 ``/v1/models``；它返回的 ``id`` 就是**下游真正要发的模型标识**：

- ``<provider>/<model>``：某家供应商的一个模型；
- ``group/<组名>``：一个路由组（额度用尽自动换成员）；
- ``auto/<model>``：magpie 自动发现的路由组。

因此面板只把 ``id`` 原样写进模型条目的 ``model_name``，不做任何拼接或猜测。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple

import httpx

from neobot_app.magpie.entry import MAGPIE_BASE_URL, is_loopback_url
from neobot_app.utils.http import httpx_verify_for_url

#: magpie 网关的默认地址（含 /v1）
DEFAULT_GATEWAY_URL = MAGPIE_BASE_URL
#: 单次读取模型目录的超时
DEFAULT_TIMEOUT_SECONDS = 5.0
#: 让 magpie 的 Usage 把这次读取记成 NeoBot 的调用（官方约定的 ``magpie-<app>``）
_USER_AGENT = "NeoBot"

_manager: Any = None


def register_manager(manager: Any) -> None:
    """登记 magpie 管理器（允许传 None = 取消登记）。"""
    global _manager
    _manager = manager


def resolve_gateway(manager: Any = None) -> Tuple[str, Optional[str]]:
    """返回 (网关 base_url, gateway_key)。"""
    source = manager if manager is not None else _manager
    url = _read_attr(source, "gateway_url") or DEFAULT_GATEWAY_URL
    key = _read_attr(source, "gateway_key")
    return (url, key)


def resolve_manager(manager: Any = None) -> Any:
    """返回登记在册的 magpie 管理器（没有登记时为 None）。

    供凭据解析按名字取 caller key 用：管理器知道网关数据目录在哪。
    """
    return manager if manager is not None else _manager


def _read_attr(source: Any, name: str) -> Optional[str]:
    if source is None:
        return None
    try:
        value = getattr(source, name, None)
    except Exception:  # noqa: BLE001 - 管理器属性不得让目录读取崩掉
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


async def fetch_catalog(manager: Any = None) -> Dict[str, Any]:
    """读取网关模型目录。

    返回 ``{"models": [{"id", "name", "provider", "context_window"}], "error": str}``：
    成功时 ``error`` 为空串；任何失败都只体现在 ``error`` 里，不抛异常。

    **没启动时一个请求都不发**：先问 magpie 自己的 ``GET /api/hello``
    （官方 ``docs/integrating.md`` 的「Find it」：答 ``{"name":"magpie",...}``
    才是 magpie），确认是本机 magpie 再去要 ``/v1/models``。只把任意本机端口
    当网关去请求，会把别的本机服务当成 magpie。
    """
    base_url, key = resolve_gateway(manager)
    if not is_loopback_url(base_url):
        return _result([], "网关地址不是本机回环地址，已拒绝读取")

    headers = {"Accept": "application/json", "User-Agent": _USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    try:
        async with httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT_SECONDS,
            trust_env=False,
            verify=httpx_verify_for_url(base_url, trust_env=False),
        ) as client:
            alive, error = await _probe_gateway(client, base_url, headers)
            if not alive:
                return _result([], error)

            endpoint = f"{base_url.rstrip('/')}/models"
            try:
                response = await client.get(endpoint, headers=headers)
            except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
                return _result([], f"读取 magpie 模型目录失败：{exc}")
    except (httpx.HTTPError, asyncio.TimeoutError, OSError) as exc:
        return _result([], f"连接 magpie 网关失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 目录读取不得让调用方崩掉
        return _result([], f"读取 magpie 模型目录失败：{exc}")

    if response.status_code != 200:
        return _result([], f"magpie 网关返回 {response.status_code}")

    try:
        payload = response.json()
    except ValueError:
        return _result([], "magpie 网关返回的不是 JSON")
    return _result(_parse_models(payload), "")


async def _probe_gateway(
    client: httpx.AsyncClient, base_url: str, headers: Dict[str, str]
) -> Tuple[bool, str]:
    """确认网关确实是本机 magpie（``GET /api/hello``）。"""
    url = _hello_endpoint(base_url)
    try:
        response = await client.get(url, headers=headers)
    except (httpx.HTTPError, asyncio.TimeoutError, OSError):
        return False, "magpie 网关未启动"
    if response.status_code != 200:
        return False, f"magpie 网关未启动（/api/hello 返回 {response.status_code}）"
    try:
        payload = response.json()
    except ValueError:
        return False, "网关地址上不是 magpie（/api/hello 不是 JSON）"
    if not isinstance(payload, dict) or "magpie" not in str(payload.get("name") or "").casefold():
        return False, "网关地址上不是 magpie"
    return True, ""


def _hello_endpoint(base_url: str) -> str:
    """``/api/hello`` 在网关根上，不在 ``/v1`` 下面。"""
    root = base_url.rstrip("/")
    if root.casefold().endswith("/v1"):
        root = root[: -len("/v1")]
    return f"{root}/api/hello"


def _parse_models(payload: Any) -> List[Dict[str, Any]]:
    data: Any = payload
    if isinstance(data, dict):
        data = data.get("data") or data.get("models") or []
    if not isinstance(data, list):
        return []

    models: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append(
            {
                "id": model_id,
                "name": _display_name(item, model_id),
                "provider": _provider_of(item, model_id),
                "context_window": _context_window_of(item),
            }
        )
    return models


def _context_window_of(item: Dict[str, Any]) -> int:
    """``/v1/models`` 条目里的上下文窗口（tokens）；缺失/非法按 0（未知）。"""
    for field in ("context_window", "context_length", "max_context_tokens"):
        value = item.get(field)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            number = int(value)
        elif isinstance(value, str):
            text = value.strip().replace("_", "").replace(",", "")
            if not text:
                continue
            try:
                number = int(float(text))
            except ValueError:
                continue
        else:
            continue
        if number > 0:
            return number
    return 0


def _display_name(item: Dict[str, Any], model_id: str) -> str:
    """magpie 的 ``/v1/models`` 条目里给人看的名字是 ``display_name``。"""
    for field in ("display_name", "name"):
        value = str(item.get(field) or "").strip()
        if value:
            return value
    return model_id


def _provider_of(item: Dict[str, Any], model_id: str) -> str:
    """``owned_by`` 是供应商；路由组的 ``id`` 是 ``group/…`` / ``auto/…``。"""
    return str(item.get("owned_by") or "").strip()


def _result(models: List[Dict[str, str]], error: str) -> Dict[str, Any]:
    return {"models": models, "error": error}
