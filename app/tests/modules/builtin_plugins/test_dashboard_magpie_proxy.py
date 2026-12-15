"""Magpie 独立页同源代理：远端访问、会话鉴权与服务端 Cookie 注入。"""

from __future__ import annotations

import socket
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from neobot_app.builtin_plugins.dashboard.config import DashboardConfig
from neobot_app.builtin_plugins.dashboard.server import DashboardServer
from neobot_app.panel_auth import PanelPasswordStore

PASSWORD = "Panel-Password-3.0"


class _NullLogger:
    def debug(self, *args, **kwargs) -> None: ...
    def info(self, *args, **kwargs) -> None: ...
    def warning(self, *args, **kwargs) -> None: ...
    def error(self, *args, **kwargs) -> None: ...
    def exception(self, *args, **kwargs) -> None: ...


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeManager:
    def __init__(self, port: int) -> None:
        self.running = True
        self.web_port = port
        self.web_key = "proxy-web-secret"

    def web_url(self) -> str:
        return f"http://127.0.0.1:{self.web_port}/?k={self.web_key}"

    def web_auth_cookie(self) -> tuple[str, str]:
        return f"magpie_web_{self.web_port}", self.web_key

    async def status(self) -> dict:
        return {
            "running": self.running,
            "installed": True,
            "version": "test",
            "busy": False,
            "error": "",
            "download": None,
            "mirrors": [],
        }

    async def restore(self) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture()
async def magpie_upstream():
    async def root(_request: web.Request) -> web.Response:
        return web.Response(text="<html>magpie-proxy-ok</html>", content_type="text/html")

    async def boot(_request: web.Request) -> web.Response:
        return web.Response(text="console.log('boot');", content_type="application/javascript")

    async def echo(request: web.Request) -> web.Response:
        body = await request.text()
        return web.json_response(
            {
                "method": request.method,
                "path": request.path,
                "query": request.query_string,
                "cookie": request.headers.get("Cookie", ""),
                "host": request.headers.get("Host", ""),
                "accept_encoding": request.headers.get("Accept-Encoding", ""),
                "body": body,
            }
        )

    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/boot.js", boot)
    app.router.add_route("*", "/api/echo", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = int(site._server.sockets[0].getsockname()[1])
    try:
        yield port
    finally:
        await runner.cleanup()


async def _start_panel(
    tmp_path: Path,
    upstream_port: int,
    *,
    base_path: str = "",
    trust_proxy: bool = False,
    allow_remote_manage: bool = True,
) -> tuple[DashboardServer, str]:
    config_path = tmp_path / "config.toml"
    config_path.write_text('version = "3.0.0-a1"\n', encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    data_dir = tmp_path / "data"
    PanelPasswordStore(data_dir / "auth.json").set_password(PASSWORD)
    server = DashboardServer(
        plugin_name="dashboard",
        config=DashboardConfig(
            host="127.0.0.1",
            port=_free_port(),
            base_path=base_path,
            magpie_web_port=upstream_port,
            trust_proxy_headers=trust_proxy,
            allow_remote_manage=allow_remote_manage,
        ),
        data_dir=data_dir,
        logger=_NullLogger(),
        config_path=config_path,
        env_path=env_path,
        backup_dir=tmp_path / "backup",
    )
    server.magpie.manager = _FakeManager(upstream_port)
    await server.start()
    return server, f"http://127.0.0.1:{server.bound_port}"


async def _login(client: httpx.AsyncClient, base: str) -> str:
    response = await client.post(base + "/api/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    return str(response.json()["csrf_token"])


async def test_magpie_proxy_requires_login_and_injects_cookie(
    tmp_path: Path, magpie_upstream: int
) -> None:
    server, base = await _start_panel(tmp_path, magpie_upstream)
    try:
        async with httpx.AsyncClient() as client:
            assert (await client.get(base + "/magpie/")).status_code == 401
            csrf = await _login(client, base)

            opened = await client.post(
                base + "/api/magpie/open",
                json={},
                headers={"X-CSRF-Token": csrf},
            )
            assert opened.status_code == 200, opened.text
            assert opened.json()["url"] == "/magpie/"

            page = await client.get(base + "/magpie/")
            assert page.status_code == 200
            assert "magpie-proxy-ok" in page.text
            asset = await client.get(
                base + "/magpie/boot.js?v=1",
                headers={"Accept-Encoding": "gzip"},
            )
            assert asset.status_code == 200 and "boot" in asset.text
            assert asset.headers.get("Cache-Control") == "public, max-age=86400, immutable"

            echo = await client.get(base + "/magpie/api/echo?x=1")
            assert echo.status_code == 200
            payload = echo.json()
            assert payload["path"] == "/api/echo"
            assert payload["query"] == "x=1"
            assert f"magpie_web_{magpie_upstream}=proxy-web-secret" in payload["cookie"]
            assert "neobot_dashboard_session" not in payload["cookie"]
            assert payload["host"] == f"127.0.0.1:{magpie_upstream}"
            assert "gzip" in payload["accept_encoding"]
            assert echo.headers.get("Cache-Control") == "no-store"

            same_origin = await client.post(
                base + "/magpie/api/echo",
                content="hello",
                headers={"Origin": base, "Content-Type": "text/plain"},
            )
            assert same_origin.status_code == 200
            assert same_origin.json()["body"] == "hello"

            cross_origin = await client.post(
                base + "/magpie/api/echo",
                content="bad",
                headers={"Origin": "https://evil.example"},
            )
            assert cross_origin.status_code == 403
    finally:
        await server.stop()


async def test_magpie_proxy_remote_manage_and_base_path(
    tmp_path: Path, magpie_upstream: int
) -> None:
    server, base = await _start_panel(
        tmp_path, magpie_upstream, base_path="/panel", trust_proxy=True
    )
    try:
        remote_headers = {"X-Forwarded-For": "203.0.113.9"}
        prefix = base + "/panel"
        async with httpx.AsyncClient() as client:
            csrf = await _login(client, prefix)
            opened = await client.post(
                prefix + "/api/magpie/open",
                json={},
                headers={**remote_headers, "X-CSRF-Token": csrf},
            )
            assert opened.status_code == 200, opened.text
            assert opened.json()["url"] == "/panel/magpie/"

            page = await client.get(prefix + "/magpie/", headers=remote_headers)
            assert page.status_code == 200
            assert "magpie-proxy-ok" in page.text
    finally:
        await server.stop()


async def test_magpie_proxy_reports_stopped_manager(
    tmp_path: Path, magpie_upstream: int
) -> None:
    server, base = await _start_panel(tmp_path, magpie_upstream)
    try:
        async with httpx.AsyncClient() as client:
            await _login(client, base)
            server.magpie.manager.running = False
            response = await client.get(base + "/magpie/")
            assert response.status_code == 503
            assert "尚未启动" in response.text
    finally:
        await server.stop()
