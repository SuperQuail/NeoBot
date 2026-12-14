"""Magpie 网关的多模态路由：生图与语音走上游原生端点。

网关只对 chat / responses / messages 提供统一的 OpenAI 形态；图片是各家自己的
接口（``images/generations``、Ark 的短路径等），所以必须经
``/v1/magpie/native/<provider>/<path>`` 转发。这里负责三件事：

* 判断一个注册模型是不是 magpie 托管；
* 从网关目录（``/v1/models``）查出模型的上游供应商（``owned_by``）；
* 生成实际请求路径，查不到时给出可读错误而不是打到错误的地址。
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

import httpx

GATEWAY_PREFIX = "http://127.0.0.1:9983"
_PROVIDER_TTL_SECONDS = 300.0
#: (网关地址, 模型 id) -> (过期时间, 上游供应商)
_provider_cache: dict[tuple[str, str], tuple[float, str]] = {}


def is_magpie_model(model: Any) -> bool:
    """注册模型是否指向本机 Magpie 网关。"""
    base_url = str(getattr(model, "base_url", "") or "").casefold()
    provider = str(getattr(model, "provider_name", "") or "").casefold()
    return base_url.startswith(GATEWAY_PREFIX) or provider == "magpie"


async def upstream_provider(client: httpx.AsyncClient, model_name: str) -> str:
    """查网关目录，返回该模型的上游供应商；查不到抛错（不猜）。"""
    key = (str(client.base_url), model_name)
    cached = _provider_cache.get(key)
    now = time.monotonic()
    if cached and cached[0] > now:
        return cached[1]
    try:
        response = await client.get("/models")
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError(f"读取 Magpie 模型目录失败：{exc}") from exc
    items = payload.get("data") if isinstance(payload, dict) else payload
    for item in items or []:
        if not isinstance(item, dict) or str(item.get("id") or "") != model_name:
            continue
        provider = str(item.get("owned_by") or "").strip()
        if provider:
            _provider_cache[key] = (now + _PROVIDER_TTL_SECONDS, provider)
            return provider
    raise RuntimeError(
        f"Magpie 目录里找不到模型 {model_name} 的供应商，无法确定图片端点；"
        "请先在网关里确认该模型可用"
    )


async def native_path(client: httpx.AsyncClient, model: Any, path: str) -> str:
    """magpie 模型的请求路径；非 magpie 原样返回。"""
    if not is_magpie_model(model):
        return path
    provider = await upstream_provider(client, str(getattr(model, "model_name", "") or ""))
    # 供应商名来自网关目录，进入路径前必须转义（防 \"../\" 之类越界）
    return f"/magpie/native/{quote(provider, safe='')}/{path.lstrip('/')}"
