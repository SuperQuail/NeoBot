"""Magpie 独立页的同源反向代理。

Magpie 自身只监听 127.0.0.1，并用每次启动随机生成的 web key 保护页面。
远端用户已经通过仪表盘登录后，可经 ``/magpie/`` 同源代理访问；代理在
服务端注入 Magpie 的鉴权 Cookie，不向浏览器暴露 web key，也不需要额外
开放 9982 端口。
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from .api_parts._common import _json_error

_PAGE_PREFIX = "/magpie"
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_REQUEST_SKIP = _HOP_BY_HOP | {
    "host",
    "cookie",
    "content-length",
    "origin",
    "referer",
}
_RESPONSE_SKIP = _HOP_BY_HOP | {
    "set-cookie",
    "transfer-encoding",
}
_DASHBOARD_COOKIE = "neobot_dashboard_session"


def _is_magpie_page_path(path: str) -> bool:
    return path == _PAGE_PREFIX or path.startswith(f"{_PAGE_PREFIX}/")


def _forward_cookie(cookie_header: str, auth_name: str, auth_value: str) -> str:
    kept: list[str] = []
    for part in str(cookie_header or "").split(";"):
        item = part.strip()
        if not item:
            continue
        name = item.split("=", 1)[0].strip()
        if name == _DASHBOARD_COOKIE or name.startswith("magpie_web_"):
            continue
        kept.append(item)
    kept.append(f"{auth_name}={auth_value}")
    return "; ".join(kept)


class MagpiePageProxy:
    """把面板同源 ``/magpie/*`` 代理到本机 Magpie web 服务。"""

    def __init__(self, console: Any) -> None:
        self.console = console
        self._session: aiohttp.ClientSession | None = None

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                # 透传上游压缩：浏览器带 Accept-Encoding 时 Magpie 压缩响应，
                # 代理直接把压缩字节转给客户端，避免远端带宽被未压缩的
                # i18n/app/providers 等大响应吃掉。
                auto_decompress=False,
                # Magpie 会在空闲时回收连接；禁用上游 keep-alive，避免复用已关闭
                # 连接导致代理偶发 ServerDisconnectedError/502「页面暂不可用」。
                connector=aiohttp.TCPConnector(
                    limit=100,
                    force_close=True,
                ),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=120),
            )
        return self._session

    async def close(self) -> None:
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()

    def _page_url(self) -> str:
        prefix = str(getattr(self.console, "base_path", "") or "")
        return f"{prefix}{_PAGE_PREFIX}/"

    def _same_origin_ok(self, request: web.Request) -> bool:
        origin = request.headers.get("Origin")
        if not origin:
            return True
        origin_host = urlsplit(origin).netloc.casefold()
        accepted = {(request.headers.get("Host") or "").casefold()}
        if getattr(self.console, "trust_proxy", False):
            for value in (request.headers.get("X-Forwarded-Host") or "").split(","):
                candidate = value.strip().casefold()
                if candidate:
                    accepted.add(candidate)
        accepted.discard("")
        return bool(origin_host and accepted and origin_host in accepted)

    def _rewrite_location(self, location: str, web_port: int) -> str:
        if not location:
            return location
        parsed = urlsplit(location)
        prefix = self._page_url()
        if not parsed.scheme and not parsed.netloc:
            if location.startswith("/"):
                return prefix.rstrip("/") + location
            return location
        if parsed.hostname in {"127.0.0.1", "localhost", "::1"} and parsed.port == web_port:
            suffix = parsed.path or "/"
            query = f"?{parsed.query}" if parsed.query else ""
            return f"{prefix}{suffix.lstrip('/')}{query}"
        return location

    async def handle(self, request: web.Request) -> web.StreamResponse:
        denied = self.console.api._require_manage(request, action="访问 Magpie 页面")
        if denied is not None:
            return denied
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not self._same_origin_ok(request):
            return _json_error("跨站请求已被拒绝", status=403)

        manager = self.console.magpie.manager
        if not getattr(manager, "running", False):
            return web.Response(
                text="Magpie 尚未启动，请先在控制台启动 Magpie。",
                status=503,
                content_type="text/plain",
                charset="utf-8",
            )
        try:
            auth_name, auth_value = manager.web_auth_cookie()
        except (AttributeError, RuntimeError):
            return web.Response(
                text="Magpie 管理入口不可用",
                status=503,
                content_type="text/plain",
                charset="utf-8",
            )

        path = self.console._strip_base(request.path)
        if path == _PAGE_PREFIX:
            target = self._page_url()
            if request.query_string:
                target = f"{target}?{request.query_string}"
            raise web.HTTPFound(target)
        tail = path[len(_PAGE_PREFIX) :].lstrip("/")
        target = f"http://127.0.0.1:{manager.web_port}/{tail}"
        if request.query_string:
            target = f"{target}?{request.query_string}"

        headers: dict[str, str] = {}
        for key, value in request.headers.items():
            lower = key.casefold()
            if lower in _REQUEST_SKIP:
                continue
            headers[key] = value
        headers["Host"] = f"127.0.0.1:{manager.web_port}"
        headers["Cookie"] = _forward_cookie(
            request.headers.get("Cookie", ""), auth_name, auth_value
        )

        body = await request.read() if request.method not in {"GET", "HEAD"} else None
        try:
            async with self._client().request(
                request.method,
                target,
                headers=headers,
                data=body,
                allow_redirects=False,
            ) as upstream:
                response_headers: dict[str, str] = {}
                for key, value in upstream.headers.items():
                    lower = key.casefold()
                    if lower in _RESPONSE_SKIP:
                        continue
                    if lower == "location":
                        value = self._rewrite_location(value, manager.web_port)
                    response_headers[key] = value
                response = web.StreamResponse(
                    status=upstream.status,
                    reason=upstream.reason,
                    headers=response_headers,
                )
                await response.prepare(request)
                if request.method != "HEAD":
                    async for chunk in upstream.content.iter_chunked(64 * 1024):
                        await response.write(chunk)
                await response.write_eof()
                return response
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger = getattr(self.console, "logger", None)
            if logger is not None:
                try:
                    logger.warning(
                        "Magpie 页面代理请求失败",
                        method=request.method,
                        path=path,
                        error_type=type(exc).__name__,
                        error=str(exc)[:300],
                    )
                except Exception:
                    pass
            return web.Response(
                text="Magpie 页面暂不可用",
                status=502,
                content_type="text/plain",
                charset="utf-8",
            )


def is_magpie_page_path(path: str) -> bool:
    """面板鉴权中间件与安全头共用：是否为受保护的 Magpie 代理路径。"""
    return _is_magpie_page_path(path)
