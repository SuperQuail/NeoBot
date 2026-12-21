"""官方 dashboard 插件：HTTP 接口与鉴权集成测试。

直接启动真实的 aiohttp 服务（随机端口）并请求，覆盖登录、CSRF、
配置读取/保存与冲突检测、.env 脱敏与插件列表等关键路径。
"""

from __future__ import annotations

import socket
import tomllib
from pathlib import Path

import httpx
import pytest

from neobot_app.builtin_plugins.dashboard.config import DashboardConfig
from neobot_app.builtin_plugins.dashboard.server import DashboardServer
from neobot_app.panel_auth import PanelPasswordStore

PASSWORD = "NeoBot-Panel-2026"


class _NullLogger:
    def debug(self, *args, **kwargs) -> None: ...
    def info(self, *args, **kwargs) -> None: ...
    def warning(self, *args, **kwargs) -> None: ...
    def error(self, *args, **kwargs) -> None: ...
    def exception(self, *args, **kwargs) -> None: ...


class _FakeAdapter:
    connected = True

    async def call_api(self, action: str, params: dict, timeout: float = 5.0):
        if action == "get_login_info":
            return {"status": "ok", "data": {"user_id": 10001, "nickname": "测试机器人"}}
        if action == "get_version_info":
            return {"status": "ok", "data": {"app_name": "NapCat", "app_version": "1.0"}}
        return {"status": "ok", "data": {}}


class _FakeSnapshot:
    def __init__(
        self,
        name: str,
        *,
        source: str = "third_party",
        hot_reload: bool = True,
        config_hot_reload: bool = True,
    ) -> None:
        self.name = name
        self.version = "1.0.0"
        self.state = "running"
        self.enabled = True
        self.path = Path("/tmp") / name
        self.kind = "package"
        self.error = None
        self.description = "测试插件"
        self.author = "tester"
        self.dependencies = ()
        self.python_dependencies = ()
        self.missing_python_dependencies = ()
        self.source = source
        self.repo = ""
        self.branch = ""
        self.homepage = ""
        self.license = ""
        self.tags = ()
        self.hot_reload = hot_reload
        self.config_hot_reload = config_hot_reload

    @property
    def official(self) -> bool:
        return self.source == "official"

    @property
    def manageable(self) -> bool:
        return not self.official

    @property
    def hot_reloadable(self) -> bool:
        return self.hot_reload and self.kind != "unknown"


class _FakeControl:
    def __init__(self, plugins_data: Path | None = None) -> None:
        self.snapshots = [
            _FakeSnapshot(
                "dashboard", source="official", hot_reload=False, config_hot_reload=False
            ),
            _FakeSnapshot("demo"),
        ]
        self.installer_available = True
        self.enabled_calls: list[tuple[str, bool]] = []
        self.reload_calls: list[str] = []
        self.proxy_mode = "system"
        self.plugins_data = Path(plugins_data or "/tmp/plugins_data")
        #: 插件配置「原地生效」消费者（bugfixes/feat(2) §6）
        self.config_consumers: dict[str, object] = {}
        self.plugin_values: dict[str, dict] = {}

    def plugin_config_path(self, name: str) -> Path:
        """插件配置一律在插件数据目录下。"""
        return self.plugins_data / name / "config.toml"

    def plugin_config_defaults(self, name: str) -> dict:
        if name == "dashboard":
            return {"host": "0.0.0.0", "port": 9981}
        return {}

    def installer_proxy(self) -> dict:
        from neobot_modloader.installer import ProxySettings

        return ProxySettings(mode=self.proxy_mode).to_dict()

    def set_installer_proxy(self, *, mode=None, host=None, port=None) -> dict:
        from neobot_modloader.installer import ProxySettings

        settings = ProxySettings(
            mode=mode or self.proxy_mode,
            host=host or "127.0.0.1",
            port=port or 7890,
        )
        self.proxy_mode = settings.mode
        return settings.to_dict()

    def config_model(self, name: str):
        if name != "dashboard":
            return None
        from neobot_app.builtin_plugins.dashboard.config import DashboardConfig

        return DashboardConfig

    def snapshot(self):
        return list(self.snapshots)

    async def set_enabled(self, name: str, enabled: bool):
        self.enabled_calls.append((name, enabled))
        from neobot_modloader import PluginOperationResult

        return PluginOperationResult(ok=True, name=name, state="running" if enabled else "unloaded")

    def plugin_config_values(self, name: str) -> dict:
        """与真实 PluginRuntime 一致：打包默认值 + 插件数据目录里保存的值。"""
        import tomllib

        merged = dict(self.plugin_config_defaults(name))
        path = self.plugin_config_path(name)
        if path.is_file():
            try:
                with path.open("rb") as handle:
                    loaded = tomllib.load(handle)
            except Exception:
                loaded = {}
            if isinstance(loaded, dict):
                merged.update(loaded)
        return merged

    def config_consumer(self, name: str):
        return self.config_consumers.get(name)

    async def reload(self, name: str):
        from neobot_modloader import PluginOperationResult

        self.reload_calls.append(name)
        return PluginOperationResult(ok=True, name=name, state="running")

    async def check_updates(self):
        return []


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _start_panel(
    tmp_path: Path,
    *,
    password: str | None = PASSWORD,
    trust_proxy: bool = False,
    services=None,
):
    config_path = tmp_path / "config.toml"
    config_path.write_text('version = "0.6.0"\n', encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("DeepSeek_APIKey=sk-super-secret\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    if password is not None:
        PanelPasswordStore(data_dir / "auth.json").set_password(password)

    control = _FakeControl(tmp_path / "plugins_data")
    server = DashboardServer(
        plugin_name="dashboard",
        config=DashboardConfig(
            host="127.0.0.1",
            port=_free_port(),
            trust_proxy_headers=trust_proxy,
        ),
        data_dir=data_dir,
        logger=_NullLogger(),
        adapter=_FakeAdapter(),
        plugin_control=control,
        services=services,
        config_path=config_path,
        env_path=env_path,
        backup_dir=tmp_path / "backup",
    )
    await server.start()
    return server, control, f"http://127.0.0.1:{server.bound_port}", config_path


@pytest.fixture()
async def panel(tmp_path: Path):
    server, control, base, config_path = await _start_panel(tmp_path)
    try:
        yield server, control, base, config_path
    finally:
        await server.stop()


async def _login(base: str, password: str = PASSWORD) -> tuple[str, str]:
    async with httpx.AsyncClient() as client:
        response = await client.post(base + "/api/auth/login", json={"password": password})
    assert response.status_code == 200, response.text
    payload = response.json()
    return payload["token"], payload["csrf_token"]


async def test_magpie_management_guard_and_download(panel, monkeypatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    server, _, base, _ = panel
    token, csrf = await _login(base)
    prefix = base + "/api/magpie/"
    control = server.magpie
    state = {
        "running": False, "installed": False, "version": "", "busy": False,
        "error": "", "mirrors": [{"id": "official", "label": "官方"}],
        "download": {
            "phase": "connecting", "mirror": "official", "mirror_label": "官方",
            "attempt": 1, "attempts": 1, "downloaded": 0, "total": 100, "percent": 0.0,
            "speed_bps": 0.0,
        },
        "private": "internal-only",
    }
    finish = asyncio.Event()

    async def download(mirror):
        await finish.wait()
        raise RuntimeError("internal-only")

    manager = AsyncMock()
    manager.status.return_value = state
    manager.install.side_effect = download
    monkeypatch.setattr(control, "manager", manager)
    async with httpx.AsyncClient() as client:
        assert (await client.get(prefix + "status")).status_code == 401
        client.headers["X-Token"] = token
        assert (await client.post(prefix + "install", json={})).status_code == 403
        client.headers["X-CSRF-Token"] = csrf
        with monkeypatch.context() as patch:
            patch.setattr(server, "_manage_plugins", False)
            assert (await client.post(prefix + "start", json={})).status_code == 403
            assert (await client.get(prefix + "catalog")).status_code == 403
        status = await client.get(prefix + "status")
        assert status.json()["web_port"] == 9982 and "internal-only" not in status.text
        assert status.json()["download"]["mirror"] == "official"
        assert status.json()["download"]["attempts"] == 1
        assert (await client.post(prefix + "install", json={"mirror": "bad"})).status_code == 400
        manager.install.assert_not_called()
        response = await client.post(prefix + "install", json={})
        assert response.json()["busy"] is True
        assert (await client.post(prefix + "install", json={})).status_code == 409
        finish.set()
        await asyncio.wait_for(control._download, timeout=2)
        manager.install.assert_awaited_once_with("auto")
        failed = await client.get(prefix + "status")
        assert failed.json()["error"] and "internal-only" not in failed.text
        assert not failed.json()["busy"]


async def test_magpie_download_can_be_cancelled(panel, monkeypatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    server, _, base, _ = panel
    token, csrf = await _login(base)
    prefix = base + "/api/magpie/"
    control = server.magpie
    state = {
        "running": False, "installed": False, "version": "", "busy": False,
        "error": "", "mirrors": [{"id": "official", "label": "官方"}],
        "download": None,
    }
    started = asyncio.Event()

    async def download(mirror):
        started.set()
        await asyncio.Event().wait()

    manager = AsyncMock()
    manager.status.return_value = state
    manager.install.side_effect = download
    monkeypatch.setattr(control, "manager", manager)
    async with httpx.AsyncClient() as client:
        client.headers["X-Token"] = token
        client.headers["X-CSRF-Token"] = csrf
        response = await client.post(prefix + "install", json={})
        assert response.status_code == 200 and response.json()["busy"] is True
        await asyncio.wait_for(started.wait(), timeout=2)
        cancelled = await client.post(prefix + "cancel", json={})
        assert cancelled.status_code == 200
        assert cancelled.json()["busy"] is False
        assert control._download is None



async def test_magpie_check_update_and_upgrade_flow(panel, monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    server, _, base, _ = panel
    token, csrf = await _login(base)
    prefix = base + "/api/magpie/"
    control = server.magpie
    state = {
        "running": True, "installed": True, "version": "0.1.6363", "busy": False,
        "error": "", "mirrors": [{"id": "official", "label": "官方"}], "download": None,
    }
    release = SimpleNamespace(version="0.1.7000")
    started = asyncio.Event()

    async def upgrade_install(mirror, *, release=None):
        started.set()
        await asyncio.Event().wait()

    manager = AsyncMock()
    manager.status.return_value = state
    manager.check_update.return_value = {
        "current": "0.1.6363", "latest": "0.1.7000", "update_available": True,
    }
    manager.latest_release.return_value = release
    manager.install.side_effect = upgrade_install
    monkeypatch.setattr(control, "manager", manager)
    async with httpx.AsyncClient() as client:
        client.headers["X-Token"] = token
        client.headers["X-CSRF-Token"] = csrf
        checked = await client.get(prefix + "check-update")
        assert checked.status_code == 200
        assert checked.json()["update_available"] is True
        assert checked.json()["latest"] == "0.1.7000"

        running = await client.post(prefix + "upgrade", json={})
        assert running.status_code == 409
        assert "停止 Magpie" in running.json()["error"]

        state["running"] = False
        assert (await client.post(prefix + "upgrade", json={"mirror": "bad"})).status_code == 400

        manager.latest_release.return_value = SimpleNamespace(version="0.1.6363")
        latest = await client.post(prefix + "upgrade", json={})
        assert latest.status_code == 409 and "已是最新" in latest.json()["error"]

        manager.latest_release.return_value = release
        response = await client.post(prefix + "upgrade", json={})
        assert response.status_code == 200 and response.json()["busy"] is True
        await asyncio.wait_for(started.wait(), timeout=2)
        manager.install.assert_awaited_once_with("auto", release=release)
        cancelled = await client.post(prefix + "cancel", json={})
        assert cancelled.status_code == 200
        assert control._download is None

def _password_change_body(**overrides) -> dict:
    return {
        "current_password": PASSWORD,
        "new_password": "Next-Password-2026",
        "confirm": "Next-Password-2026",
        **overrides,
    }


async def test_password_change_requires_session_csrf_and_manage_permission(panel) -> None:
    server, _, base, _ = panel
    token, csrf = await _login(base)
    headers = {"X-Token": token, "X-CSRF-Token": csrf}
    async with httpx.AsyncClient() as client:
        no_session = await client.post(base + "/api/auth/password", json=_password_change_body())
        no_csrf = await client.post(
            base + "/api/auth/password", headers={"X-Token": token}, json=_password_change_body()
        )
        server._manage_plugins = False
        readonly = await client.post(base + "/api/auth/password", headers=headers, json=_password_change_body())
    assert no_session.status_code == 401
    assert no_csrf.status_code == 403
    assert readonly.status_code == 403
    assert server.passwords.revision == 1
    assert server.passwords.verify(PASSWORD)


async def test_password_change_respects_remote_manage_policy(tmp_path: Path) -> None:
    server, _, base, _ = await _start_panel(tmp_path, trust_proxy=True)
    try:
        token, csrf = await _login(base)
        server._allow_remote_manage = False
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/auth/password",
                headers={"X-Token": token, "X-CSRF-Token": csrf, "X-Forwarded-For": "203.0.113.9"},
                json=_password_change_body(),
            )
        assert response.status_code == 403
        assert "远程管理已关闭" in response.json()["error"]
        assert server.passwords.revision == 1
    finally:
        await server.stop()


@pytest.mark.parametrize(
    "overrides",
    [
        {"confirm": "Different-Password-2026"},
        {"new_password": "short", "confirm": "short"},
        {"new_password": " " + PASSWORD, "confirm": " " + PASSWORD},
        {"new_password": "!" * 8, "confirm": "!" * 8},
        {"new_password": "x" * 129, "confirm": "x" * 129},
        {"current_password": 12345678},
        {"new_password": None, "confirm": None},
    ],
)
async def test_password_change_rejects_invalid_fields_without_mutation(panel, overrides) -> None:
    server, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/password",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=_password_change_body(**overrides),
        )
        me = await client.get(base + "/api/auth/me", headers={"X-Token": token})
    assert response.status_code == 400
    assert me.status_code == 200
    assert server.passwords.revision == 1
    assert server.passwords.verify(PASSWORD)
    assert PASSWORD not in response.text


async def test_password_change_wrong_current_preserves_session_and_rate_limits(panel) -> None:
    server, _, base, _ = panel
    token, csrf = await _login(base)
    server.limiter.max_failures = 1
    headers = {"X-Token": token, "X-CSRF-Token": csrf}
    async with httpx.AsyncClient() as client:
        wrong = await client.post(
            base + "/api/auth/password",
            headers=headers,
            json=_password_change_body(current_password="Incorrect-Password-2026"),
        )
        me = await client.get(base + "/api/auth/me", headers={"X-Token": token})
        limited = await client.post(base + "/api/auth/password", headers=headers, json=_password_change_body())
    assert wrong.status_code == 403
    assert wrong.json()["error"] == "当前密码不正确"
    assert me.status_code == 200
    assert limited.status_code == 429
    assert server.passwords.revision == 1
    assert server.passwords.verify(PASSWORD)


async def test_password_change_revokes_every_session_and_requires_new_login(panel) -> None:
    server, _, base, _ = panel
    first, csrf = await _login(base)
    second, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        changed = await client.post(
            base + "/api/auth/password",
            headers={"X-Token": first, "X-CSRF-Token": csrf},
            json=_password_change_body(),
        )
        old_sessions = [
            await client.get(base + "/api/auth/me", headers={"X-Token": token}) for token in (first, second)
        ]
        old_login = await client.post(base + "/api/auth/login", json={"password": PASSWORD})
        new_login = await client.post(base + "/api/auth/login", json={"password": "Next-Password-2026"})
        setup = await client.post(base + "/api/auth/setup", json={"password": PASSWORD, "confirm": PASSWORD})
    assert changed.status_code == 200
    assert changed.json() == {"ok": True, "reauthenticate": True, "message": "密码已修改，请重新登录"}
    assert "max-age=0" in changed.headers["set-cookie"].lower()
    assert changed.headers["cache-control"] == "no-store"
    assert [response.status_code for response in old_sessions] == [401, 401]
    assert old_login.status_code == 401
    assert new_login.status_code == 200
    assert setup.status_code == 400
    assert server.passwords.revision == 2
    assert PASSWORD not in changed.text
    assert "Next-Password-2026" not in changed.text


async def test_password_change_detects_revision_change_while_reading_body(panel, monkeypatch) -> None:
    server, _, base, _ = panel
    token, csrf = await _login(base)
    original_read = server.api._read_json

    async def read_then_reset(request):
        body = await original_read(request)
        server.passwords.set_password("External-Reset-2026")
        return body

    monkeypatch.setattr(server.api, "_read_json", read_then_reset)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/password",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=_password_change_body(),
        )
    assert response.status_code == 401
    assert server.passwords.revision == 2
    assert server.passwords.verify("External-Reset-2026")
    assert not server.passwords.verify("Next-Password-2026")


async def test_password_change_write_failure_does_not_revoke_session_or_echo_secrets(panel, monkeypatch) -> None:
    server, _, base, _ = panel
    token, csrf = await _login(base)

    def fail_write(_payload):
        raise OSError("private storage path or secret must not reach the response")

    monkeypatch.setattr(server.passwords, "_write", fail_write)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/password",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=_password_change_body(),
        )
        me = await client.get(base + "/api/auth/me", headers={"X-Token": token})
    assert response.status_code == 500
    assert response.json()["error"] == "密码保存失败，请稍后重试"
    assert me.status_code == 200
    assert server.passwords.revision == 1
    assert server.passwords.verify(PASSWORD)


async def test_healthz_and_auth_status(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        health = await client.get(base + "/healthz")
        status = await client.get(base + "/api/auth/status")

    assert health.status_code == 200
    assert health.json()["ok"] is True
    assert status.status_code == 200
    assert status.json()["authenticated"] is False


async def test_login_rejects_wrong_password(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/login", json={"password": "wrong-password"}
        )

    assert response.status_code == 401
    assert response.json()["ok"] is False


async def test_status_reports_password_configured(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/auth/status")

    payload = response.json()
    assert payload["configured"] is True
    assert payload["setup_required"] is False
    assert payload["loopback"] is True


async def test_unconfigured_panel_blocks_external_access(tmp_path: Path) -> None:
    """未设置密码时，外网来源必须被拒绝，且提示设置方式。"""
    server, _, base, _ = await _start_panel(
        tmp_path, password=None, trust_proxy=True
    )
    try:
        headers = {"X-Forwarded-For": "203.0.113.9"}
        async with httpx.AsyncClient() as client:
            status = await client.get(base + "/api/auth/status", headers=headers)
            overview = await client.get(base + "/api/overview", headers=headers)
            login = await client.post(
                base + "/api/auth/login", json={"password": PASSWORD}, headers=headers
            )
            setup = await client.post(
                base + "/api/auth/setup",
                json={"password": PASSWORD, "confirm": PASSWORD},
                headers=headers,
            )

        assert status.json()["loopback"] is False
        assert status.json()["setup_allowed"] is False
        assert overview.status_code == 403
        assert "外网" in overview.json()["error"]
        assert login.status_code == 403
        assert setup.status_code == 403
        assert server.passwords.configured is False
    finally:
        await server.stop()


async def test_forwarded_for_cannot_forge_loopback(tmp_path: Path) -> None:
    """客户端伪造 X-Forwarded-For 不能把自己变成「本机」，从而抢设面板密码。

    可信代理会把真实客户端地址追加到 XFF **末尾**；客户端自己带的那些项在最左边，
    因此只有最右一项可用于判定来源。旧实现取 split(",")[0]，任何人加一个
    ``X-Forwarded-For: 127.0.0.1`` 就能通过「仅本机可设置密码」。
    """
    server, _, base, _ = await _start_panel(tmp_path, password=None, trust_proxy=True)
    try:
        spoofed = {"X-Forwarded-For": "127.0.0.1, 203.0.113.9"}
        async with httpx.AsyncClient() as client:
            status = await client.get(base + "/api/auth/status", headers=spoofed)
            setup = await client.post(
                base + "/api/auth/setup",
                json={"password": PASSWORD, "confirm": PASSWORD},
                headers=spoofed,
            )

        assert status.json()["loopback"] is False
        assert setup.status_code == 403
        assert server.passwords.configured is False
    finally:
        await server.stop()


async def test_login_works_behind_reverse_proxy_with_forwarded_host(
    tmp_path: Path,
) -> None:
    """经反向代理访问（Host 被改写）时登录必须可用。

    文档推荐「公网经 HTTPS 反向代理访问」：浏览器地址栏是域名，而到达 NeoBot 的
    Host 可能是 127.0.0.1:9981。只比 Host 会让登录/首设密码永久 403，面板彻底
    不可用；开启 trust_proxy_headers 时应接受代理写入的 X-Forwarded-Host。
    """
    server, _, base, _ = await _start_panel(tmp_path, trust_proxy=True)
    try:
        headers = {
            "Origin": "https://bot.example.com",
            "X-Forwarded-Host": "bot.example.com",
        }
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/auth/login", json={"password": PASSWORD}, headers=headers
            )

        assert response.status_code == 200, response.text
    finally:
        await server.stop()


async def test_login_rejects_origin_not_matching_forwarded_host(
    tmp_path: Path,
) -> None:
    server, _, base, _ = await _start_panel(tmp_path, trust_proxy=True)
    try:
        headers = {
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "bot.example.com",
        }
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/auth/login", json={"password": PASSWORD}, headers=headers
            )

        assert response.status_code == 403
    finally:
        await server.stop()


async def test_unconfigured_panel_allows_loopback_setup(tmp_path: Path) -> None:
    """本机访问未配置密码的面板时，只允许进入设置流程。"""
    server, _, base, _ = await _start_panel(tmp_path, password=None)
    try:
        async with httpx.AsyncClient() as client:
            status = await client.get(base + "/api/auth/status")
            blocked = await client.get(base + "/api/overview")
            weak = await client.post(
                base + "/api/auth/setup", json={"password": "short", "confirm": "short"}
            )
            mismatch = await client.post(
                base + "/api/auth/setup",
                json={"password": PASSWORD, "confirm": PASSWORD + "x"},
            )
            ok = await client.post(
                base + "/api/auth/setup",
                json={"password": PASSWORD, "confirm": PASSWORD},
            )
            overview = await client.get(
                base + "/api/overview", headers={"X-Token": ok.json()["token"]}
            )

        assert status.json()["setup_allowed"] is True
        assert blocked.status_code == 403
        assert blocked.json()["setup_required"] is True
        assert weak.status_code == 400
        assert mismatch.status_code == 400
        assert ok.status_code == 200
        assert server.passwords.verify(PASSWORD) is True
        assert overview.status_code == 200
    finally:
        await server.stop()


async def test_password_change_invalidates_existing_sessions(panel) -> None:
    server, _, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        before = await client.get(base + "/api/overview", headers={"X-Token": token})
        server.passwords.set_password("NeoBot-Rotated-2026")
        after = await client.get(base + "/api/overview", headers={"X-Token": token})
        relogin = await client.post(
            base + "/api/auth/login", json={"password": "NeoBot-Rotated-2026"}
        )

    assert before.status_code == 200
    assert after.status_code == 401
    assert relogin.status_code == 200


async def test_requires_authentication(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/overview")

    assert response.status_code == 401


async def test_overview_returns_bot_and_stats(panel) -> None:
    _, _, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/overview", headers={"X-Token": token})

    assert response.status_code == 200
    payload = response.json()
    assert payload["bot_nickname"] == "测试机器人"
    assert payload["bot_user_id"] == 10001
    assert payload["app_name"] == "NapCat"
    assert payload["online"] is True


async def test_write_requires_csrf(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        without = await client.post(
            base + "/api/plugins/demo/toggle", headers={"X-Token": token}
        )
        with_token = await client.post(
            base + "/api/plugins/demo/toggle",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
        )

    assert without.status_code == 403
    assert with_token.status_code == 200
    assert with_token.json()["ok"] is True


async def test_plugins_payload_marks_official(panel) -> None:
    _, _, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/plugins", headers={"X-Token": token})

    items = {item["name"]: item for item in response.json()["items"]}
    assert items["dashboard"]["official"] is True
    assert items["dashboard"]["manageable"] is False
    assert items["demo"]["official"] is False
    assert response.json()["console_plugin"] == "dashboard"


async def test_config_read_and_save_roundtrip(panel) -> None:
    _, _, base, config_path = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        read = await client.get(base + "/api/config", headers={"X-Token": token})
        assert read.status_code == 200
        document = read.json()
        assert document["revision"]
        # 面板插件自己的配置已不在 config.toml，这里用 [debug] 验证回环
        assert document["config"]["debug"]["retention_days"] == 10

        payload = {
            "revision": document["revision"],
            "mode": "form",
            "config": {
                **document["config"],
                "debug": {**document["config"]["debug"], "retention_days": 20},
            },
            "reload": False,
        }
        saved = await client.post(
            base + "/api/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=payload,
        )

    assert saved.status_code == 200, saved.text
    assert saved.json()["config"]["debug"]["retention_days"] == 20
    assert "retention_days = 20" in config_path.read_text(encoding="utf-8")


async def test_config_save_detects_conflict(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        read = await client.get(base + "/api/config", headers={"X-Token": token})
        stale = read.json()["revision"]
        payload = {"revision": stale, "mode": "form", "config": read.json()["config"]}
        first = await client.post(
            base + "/api/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=payload,
        )
        second = await client.post(
            base + "/api/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json=payload,
        )

    assert first.status_code == 200
    assert second.status_code == 409


async def test_config_save_rejects_invalid_payload(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"revision": None, "mode": "form", "config": {"dashboard": {"port": "abc"}}},
        )

    assert response.status_code == 400
    assert response.json()["errors"]


async def test_env_never_exposes_secret(panel) -> None:
    """敏感键只返回「是否已设置」：既无明文，也无掩码片段，且没有取回明文的接口。"""
    _, _, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/env", headers={"X-Token": token})
        legacy = await client.get(
            base + "/api/config/env/DeepSeek_APIKey/value", headers={"X-Token": token}
        )

    payload = listed.json()
    entry = {item["key"]: item for item in payload["items"]}["DeepSeek_APIKey"]
    assert entry["value"] == ""
    assert entry["has_value"] is True
    assert entry["masked"] is True
    assert entry["sensitive"] is True
    assert "source" not in payload
    assert payload["secret_policy"] == "write_only"
    assert "sk-super-secret" not in listed.text
    assert legacy.status_code >= 400
    assert "sk-super-secret" not in legacy.text


def test_env_manager_keeps_secret_when_value_blank(tmp_path: Path) -> None:
    """.env 保存：留空 = 保持原密钥，占位符不会被写回文件。"""
    from neobot_app.builtin_plugins.dashboard.config_manager import EnvFileManager

    env_path = tmp_path / ".env"
    env_path.write_text("DeepSeek_APIKey=sk-original\n", encoding="utf-8")
    manager = EnvFileManager(env_path=env_path, backup_dir=tmp_path / "backup")

    manager.save(updates={"DeepSeek_APIKey": "", "Other_URL": "https://example.com"})
    text = env_path.read_text(encoding="utf-8")
    assert "DeepSeek_APIKey=sk-original" in text
    assert "Other_URL=https://example.com" in text

    manager.save(updates={"DeepSeek_APIKey": "••••••••"})
    assert "DeepSeek_APIKey=sk-original" in env_path.read_text(encoding="utf-8")

    manager.save(updates={"DeepSeek_APIKey": "sk-updated"})
    assert "DeepSeek_APIKey=sk-updated" in env_path.read_text(encoding="utf-8")


def test_env_in_file_distinguishes_real_builtin_and_placeholder(tmp_path: Path) -> None:
    from neobot_app.builtin_plugins.dashboard.config_manager import EnvFileManager

    path = tmp_path / ".env"
    path.write_text("DeepSeek_URL=https://example.com\nCUSTOM_VALUE=hello\n", encoding="utf-8")
    manager = EnvFileManager(env_path=path, backup_dir=tmp_path / "backup")
    items = {item["key"]: item for item in manager.read()["items"]}
    assert items["DeepSeek_URL"]["builtin"] is True
    assert items["DeepSeek_URL"]["in_file"] is True
    assert items["CUSTOM_VALUE"]["in_file"] is True
    placeholders = [item for item in items.values() if not item["in_file"]]
    assert placeholders and all(item["builtin"] and item["line"] == 0 for item in placeholders)


def test_env_delete_wins_over_edit_and_updates_process_environment(tmp_path: Path, monkeypatch) -> None:
    import os
    from neobot_app.builtin_plugins.dashboard.config_manager import EnvFileManager

    path = tmp_path / ".env"
    path.write_text("DeepSeek_APIKey=old-secret\nCUSTOM_VALUE=hello\n", encoding="utf-8")
    monkeypatch.setenv("DeepSeek_APIKey", "old-secret")
    monkeypatch.setenv("CUSTOM_VALUE", "hello")
    manager = EnvFileManager(env_path=path, backup_dir=tmp_path / "backup")
    result = manager.save(
        updates={"DeepSeek_APIKey": "new-secret", "CUSTOM_VALUE": ""},
        deletes=["DeepSeek_APIKey", "CUSTOM_VALUE"],
    )
    assert "DeepSeek_APIKey=" not in path.read_text(encoding="utf-8")
    assert "CUSTOM_VALUE=" not in path.read_text(encoding="utf-8")
    assert "DeepSeek_APIKey" not in os.environ and "CUSTOM_VALUE" not in os.environ
    items = {item["key"]: item for item in result["items"]}
    assert items["DeepSeek_APIKey"]["in_file"] is False
    assert "CUSTOM_VALUE" not in items
    assert "new-secret" not in str(result)


async def test_env_delete_and_reload_via_api(panel, monkeypatch) -> None:
    from neobot_app.builtin_plugins.dashboard.api import DashboardApi

    server, _, base, _ = panel
    path = server.env_manager.env_path
    path.write_text("DeepSeek_URL=https://example.com\nCUSTOM_VALUE=hello\n", encoding="utf-8")
    reloaded = []

    async def reload_config(self, **kwargs):
        # 保存 .env 会带 extra_changed_paths 声明 env 变更（issue #74）
        reloaded.append(path.read_text(encoding="utf-8"))
        return {"ok": True, "message": "重载成功"}

    monkeypatch.setattr(DashboardApi, "_reload_config", reload_config)
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/env", headers={"X-Token": token})
        response = await client.post(
            base + "/api/config/env",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"deletes": ["DeepSeek_URL"], "revision": listed.json()["revision"], "reload": True},
        )
    assert response.status_code == 200, response.text
    assert response.json()["applied"] is True
    assert len(reloaded) == 1 and "DeepSeek_URL=" not in reloaded[0]
    assert "CUSTOM_VALUE=hello" in reloaded[0]
    items = {item["key"]: item for item in response.json()["items"]}
    assert items["DeepSeek_URL"]["in_file"] is False


async def test_env_add_platform_writes_url_and_key(panel) -> None:
    """一键添加 API 供应商：写入 <平台名>_URL 与 <平台名>_APIKey，响应不含明文 Key。"""
    server, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/env", headers={"X-Token": token})
        response = await client.post(
            base + "/api/config/env/platform",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={
                "name": "MyProvider",
                "url": "https://api.example.com/v1",
                "api_key": "sk-my-provider-secret",
                "revision": listed.json()["revision"],
            },
        )

    assert response.status_code == 200, response.text
    text = server.env_manager.env_path.read_text(encoding="utf-8")
    assert "MyProvider_URL=https://api.example.com/v1" in text
    assert "MyProvider_APIKey=sk-my-provider-secret" in text
    platforms = {item["name"]: item for item in response.json()["platforms"]}
    assert platforms["MyProvider"]["url"] == "https://api.example.com/v1"
    assert platforms["MyProvider"]["has_key"] is True
    assert "sk-my-provider-secret" not in response.text


async def test_env_add_platform_validates_input(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        bad_name = await client.post(
            base + "/api/config/env/platform",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"name": "我的平台", "url": "https://api.example.com"},
        )
        bad_url = await client.post(
            base + "/api/config/env/platform",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"name": "MyProvider", "url": "api.example.com"},
        )

    assert bad_name.status_code == 400
    assert "平台名" in bad_name.json()["error"]
    assert bad_url.status_code == 400
    assert "http" in bad_url.json()["error"]


async def test_models_library_crud_and_assignments(panel) -> None:
    """模型库单独存储：面板可新增/改绑/删除，调用方只引用 model_ref（引用名）。"""
    _, _, base, config_path = panel
    token, csrf = await _login(base)
    headers = {"X-Token": token, "X-CSRF-Token": csrf}
    entry = {
        "model_ref": "my-flux",
        "display_name": "自定义生图模型",
        "provider": "SiliconFlow",
        "model_name": "black-forest-labs/FLUX.1-dev",
        "native_vision": False,
        "balance_query_hint": "",
    }
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/models", headers={"X-Token": token})
        created = await client.post(
            base + "/api/config/models/library",
            headers=headers,
            json={"action": "upsert", "entry": entry, "revision": listed.json()["revision"]},
        )
        after_create = await client.get(base + "/api/config/models", headers={"X-Token": token})
        bound = await client.post(
            base + "/api/config/models/assignments",
            headers=headers,
            json={
                "assignments": {"creator_image_models": ["my-flux"]},
                "revision": after_create.json()["revision"],
            },
        )
        blocked = await client.post(
            base + "/api/config/models/library",
            headers=headers,
            json={"action": "delete", "model_ref": "my-flux", "revision": bound.json()["revision"]},
        )

    assert created.status_code == 200, created.text
    library = {item["model_ref"]: item for item in created.json()["models"]["library"]}
    assert library["my-flux"]["model_name"] == "black-forest-labs/FLUX.1-dev"
    assert library["my-flux"]["assigned"] is False
    assert bound.status_code == 200, bound.text
    assert bound.json()["models"]["assignments"]["creator_image_models"] == ["my-flux"]
    # 仍被调用方引用时不允许删除
    assert blocked.status_code == 400
    assert "引用" in blocked.json()["error"]
    raw = config_path.read_text(encoding="utf-8")
    assert 'model_ref = "my-flux"' in raw
    assert 'display_name = "自定义生图模型"' in raw
    assert "creator_image_models = [\"my-flux\"]" in raw


async def test_magpie_model_save_prunes_meaningless_fields(panel) -> None:
    """Magpie 条目：对网关无意义的字段（代理 / 余额提示 / 计费参数）不落盘，并被回报。

    原生供应商条目不受影响 —— 那两个开关对它是真生效的。
    """
    _, _, base, config_path = panel
    token, csrf = await _login(base)
    headers = {"X-Token": token, "X-CSRF-Token": csrf}
    magpie_entry = {
        "model_ref": "gw-flash",
        "model_type": "chat",
        "display_name": "网关模型",
        "provider": "magpie",
        "model_name": "deepseek/deepseek-flash",
        "use_system_proxy": True,
        "balance_query_hint": "GET https://api.deepseek.com/user/balance",
        "billing_config": {"price_per_call": 0.01},
    }
    native_entry = {
        "model_ref": "native-flash",
        "model_type": "chat",
        "display_name": "原生模型",
        "provider": "DeepSeek",
        "model_name": "deepseek-flash",
        "use_system_proxy": True,
        "balance_query_hint": "GET https://api.deepseek.com/user/balance",
    }
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/models", headers={"X-Token": token})
        saved = await client.post(
            base + "/api/config/models/library",
            headers=headers,
            json={
                "action": "upsert",
                "entry": magpie_entry,
                "revision": listed.json()["revision"],
            },
        )
        assert saved.status_code == 200, saved.text
        assert sorted(saved.json()["pruned_fields"]) == [
            "balance_query_hint",
            "billing_config",
            "use_system_proxy",
        ]
        saved_native = await client.post(
            base + "/api/config/models/library",
            headers=headers,
            json={
                "action": "upsert",
                "entry": native_entry,
                "revision": saved.json()["revision"],
            },
        )
        assert saved_native.status_code == 200, saved_native.text
        assert not saved_native.json().get("pruned_fields")

    raw = config_path.read_text(encoding="utf-8")
    gw_section = raw.split('model_ref = "gw-flash"')[1].split('model_ref = "native-flash"')[0]
    assert "use_system_proxy" not in gw_section
    assert "balance_query_hint" not in gw_section
    assert "billing_config" not in gw_section
    native_section = raw.split('model_ref = "native-flash"')[1]
    assert "use_system_proxy = true" in native_section
    assert "balance_query_hint" in native_section


async def test_models_view_exposes_options_and_proxy_flag(panel) -> None:
    """模型库视图需提供下拉候选值与代理开关，字段描述带 options。"""
    _, _, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/config/models", headers={"X-Token": token})

    payload = response.json()
    assert "DeepSeek" in payload["provider_options"]
    assert isinstance(payload["model_name_options"], list)
    entry = next(item for item in payload["library"] if item["model_ref"] == "deepseek-flash")
    assert entry["use_system_proxy"] is False
    assert entry["entry"]["use_system_proxy"] is False

    fields = {field["name"]: field for field in payload["entry_schema"]}
    assert fields["use_system_proxy"]["type"] == "bool"
    assert fields["provider"]["kind"] == "scalar"
    settings = {field["name"]: field for field in fields["settings"]["fields"]}
    assert settings["image_api"]["options"] == ["auto", "edits", "generations"]
    assert settings["image_api"]["options_strict"] is True
    assert "image_reference_param" in settings
    # 已由 Magpie 托管淘汰的字段不再暴露（配置迁移会删除这些键）
    for removed in (
        "deepseek_thinking_mode",
        "deepseek_reasoning_effort",
        "deepseek_random_thinking_probability",
        "enabled_params",
        "extra_body",
    ):
        assert removed not in settings


async def test_models_view_exposes_reasoning_effort(panel) -> None:
    """推理强度是模型条目顶层字段：schema 带分组/显示名，列表行带原始值与展示文案。"""
    _, _, base, _ = panel
    token, csrf = await _login(base)
    headers = {"X-Token": token, "X-CSRF-Token": csrf}
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/models", headers={"X-Token": token})
        payload = listed.json()
        saved = await client.post(
            base + "/api/config/models/library",
            headers=headers,
            json={
                "action": "upsert",
                "entry": {
                    "model_ref": "claude-probe",
                    "display_name": "Claude 推理强度探针",
                    "provider": "Anthropic",
                    "model_name": "claude-sonnet-4",
                    "model_type": "chat",
                    "reasoning_effort": "claude:max",
                },
                "revision": payload["revision"],
            },
        )

    entry_schema = {field["name"]: field for field in payload["entry_schema"]}
    effort = entry_schema["reasoning_effort"]
    assert effort["options"] == [
        "",
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "claude:low",
        "claude:medium",
        "claude:high",
        "claude:xhigh",
        "claude:max",
    ]
    assert effort["options_strict"] is True
    # 每个可选值都要有中文显示名；Claude 系档位必须能被一眼认出来（用户需求）。
    assert set(effort["option_labels"]) == set(effort["options"])
    assert all(label.strip() for label in effort["option_labels"].values())
    assert all(
        "Claude 系" in effort["option_labels"][value]
        for value in effort["options"]
        if value.startswith("claude:")
    )
    assert effort["option_groups"] == [
        {
            "label": "OpenAI 系（reasoning_effort）",
            "options": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
        },
        {
            "label": "Claude 系（output_config.effort）",
            "options": ["claude:low", "claude:medium", "claude:high", "claude:xhigh", "claude:max"],
        },
    ]

    library = {item["model_ref"]: item for item in payload["library"]}
    assert library["deepseek-flash-high"]["reasoning_effort"] == "high"
    assert library["deepseek-flash-high"]["reasoning_effort_label"] == "high"
    assert library["deepseek-flash-off"]["reasoning_effort"] == ""
    assert library["deepseek-flash-off"]["reasoning_effort_label"] == ""

    assert saved.status_code == 200, saved.text
    saved_library = {item["model_ref"]: item for item in saved.json()["models"]["library"]}
    assert saved_library["claude-probe"]["reasoning_effort"] == "claude:max"
    assert saved_library["claude-probe"]["reasoning_effort_label"] == "Claude 系 · max"


async def test_models_test_endpoint_reports_missing_credentials(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        missing = await client.post(
            base + "/api/config/models/test",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"model_ref": "deepseek-flash"},
        )
        unknown = await client.post(
            base + "/api/config/models/test",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"model_ref": "no-such-model"},
        )

    assert missing.status_code == 200
    payload = missing.json()
    assert payload["ok"] is False
    assert "未配置" in payload["message"]
    assert payload["proxy"] is False
    assert unknown.status_code == 404


async def test_models_test_endpoint_returns_probe_result(panel, monkeypatch) -> None:
    from neobot_app.builtin_plugins.dashboard import model_probe

    calls: list[dict] = []

    async def fake_probe(**kwargs):
        calls.append(kwargs)
        return model_probe.ModelProbeResult(
            ok=True,
            reachable=True,
            authorized=True,
            model_found=True,
            status=200,
            latency_ms=42,
            url="https://api.example.com/models",
            proxy=kwargs["use_system_proxy"],
            message="连接正常，模型可用",
        )

    monkeypatch.setattr(model_probe, "probe_model", fake_probe)
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/config/models/test",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={
                "entry": {
                    "key": "draft-model",
                    "provider": "MyProvider",
                    "model_name": "my-model",
                    "use_system_proxy": True,
                }
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["latency_ms"] == 42
    assert payload["proxy"] is True
    assert calls and calls[-1]["use_system_proxy"] is True
    assert calls[-1]["provider"] == "MyProvider"


async def test_models_assignments_reject_unknown_key(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/models", headers={"X-Token": token})
        response = await client.post(
            base + "/api/config/models/assignments",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={
                "assignments": {"primary_chat_model": "not-in-library"},
                "revision": listed.json()["revision"],
            },
        )

    assert response.status_code == 400
    assert "模型库中不存在" in response.json()["error"]


async def test_env_save_updates_file(panel) -> None:
    _, _, base, _ = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/config/env", headers={"X-Token": token})
        response = await client.post(
            base + "/api/config/env",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={
                "revision": listed.json()["revision"],
                "updates": {"MyProvider_URL": "https://example.com/v1"},
                "deletes": [],
            },
        )

    assert response.status_code == 200
    assert "MyProvider_URL=https://example.com/v1" in panel[0].env_manager.env_path.read_text(encoding="utf-8")


async def test_plugins_payload_reports_hot_reload_and_proxy(panel) -> None:
    """插件列表必须带热重载标注、插件配置路径与代理设置。"""
    _, control, base, _ = panel
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/plugins", headers={"X-Token": token})

    payload = response.json()
    items = {item["name"]: item for item in payload["items"]}
    assert items["demo"]["hot_reload"] is True
    assert items["demo"]["config_hot_reload"] is True
    assert items["dashboard"]["official"] is True
    # 官方与第三方插件的配置都在插件数据目录，不再有本体 config.toml 分区
    assert items["dashboard"]["config_path"] == str(
        control.plugins_data / "dashboard" / "config.toml"
    )
    assert items["demo"]["config_path"] == str(control.plugins_data / "demo" / "config.toml")
    assert payload["proxy"]["mode"] == "system"
    assert payload["proxy_modes"] == ["system", "none", "custom"]


async def test_plugins_proxy_save_writes_config(panel) -> None:
    """切换插件下载代理：写入 config.toml 的 [plugins] 并校验非法输入。"""
    server, _, base, config_path = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        saved = await client.post(
            base + "/api/plugins/proxy",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"mode": "custom", "host": "127.0.0.1", "port": 1080},
        )
        invalid = await client.post(
            base + "/api/plugins/proxy",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"mode": "bogus"},
        )

    assert saved.status_code == 200, saved.text
    assert saved.json()["proxy"]["mode"] == "custom"
    raw = config_path.read_text(encoding="utf-8")
    assert 'proxy_mode = "custom"' in raw
    assert "proxy_port = 1080" in raw
    assert invalid.status_code == 400
    assert server.plugin_control.proxy_mode == "custom"


async def test_manage_plugins_switch_follows_plugin_config_file(panel) -> None:
    """manage_plugins 改为 false 后立即生效：管理员不会把自己锁在外面。"""
    server, _, base, _ = panel
    token, _ = await _login(base)

    (server.data_dir / "config.toml").write_text(
        "manage_plugins = false\n", encoding="utf-8"
    )

    async with httpx.AsyncClient() as client:
        listed = await client.get(base + "/api/plugins", headers={"X-Token": token})
        denied = await client.post(base + "/api/plugins/demo/toggle", headers={"X-Token": token})

    assert listed.json()["manage_enabled"] is False
    assert denied.status_code == 403


async def test_official_plugin_config_read_and_save(panel) -> None:
    """官方插件配置写在插件数据目录，不再碰本体 config.toml。"""
    _, control, base, config_path = panel
    before = config_path.read_text(encoding="utf-8")
    target = control.plugins_data / "dashboard" / "config.toml"
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        read = await client.get(
            base + "/api/plugins/dashboard/config", headers={"X-Token": token}
        )
        payload = read.json()
        saved = await client.post(
            base + "/api/plugins/dashboard/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={
                "config": {"log_buffer_size": 600},
                "revision": payload["revision"],
            },
        )
        invalid = await client.post(
            base + "/api/plugins/dashboard/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"config": {"port": 70000}, "revision": payload["revision"]},
        )
        conflict = await client.post(
            base + "/api/plugins/dashboard/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"config": {"port": 9982}, "revision": payload["revision"]},
        )

    assert read.status_code == 200, read.text
    assert payload["official"] is True
    assert payload["path"] == str(target)
    assert payload["exists"] is False  # 还没保存过：按默认值渲染
    assert payload["config"]["port"] == 9981
    assert any(field["name"] == "port" for field in payload["schema"])
    assert payload["config_hot_reload"] is False

    assert saved.status_code == 200, saved.text
    raw = target.read_text(encoding="utf-8")
    assert "log_buffer_size = 600" in raw
    assert saved.json()["exists"] is True
    # 本体 config.toml 保持不变
    assert config_path.read_text(encoding="utf-8") == before

    assert invalid.status_code == 400
    assert invalid.json()["errors"]
    assert conflict.status_code == 409


async def test_logs_endpoint_shape(panel) -> None:
    server, _, base, _ = panel
    server.metrics.record_log(
        {
            "message": "请求失败",
            "timestamp": 1234.5,
            "file": "reply.py",
            "line": 42,
            "function": "reply",
            "fields": {"operation": "test"},
            "exception": {"type": "ValueError", "message": "无效请求", "traceback": "trace"},
        }
    )
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/logs", headers={"X-Token": token})

    payload = response.json()
    assert payload["ok"] is True
    assert isinstance(payload["items"], list)
    assert "last_id" in payload
    item = payload["items"][-1]
    assert item["timestamp"] == 1234.5
    assert item["file"] == "reply.py" and item["line"] == 42 and item["function"] == "reply"
    assert item["fields"] == {"operation": "test"}
    assert item["exception"]["type"] == "ValueError"


# ── 会话建立前端点的跨站防护（登录 / 首次设置密码没有 CSRF token 可用） ──


async def test_auth_login_rejects_non_json_content_type(panel) -> None:
    """跨站表单只能发 urlencoded/multipart/text-plain，这条把表单类提交挡在门外。"""
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/login",
            content=b'{"password": "x"}',
            headers={"Content-Type": "text/plain"},
        )

    assert response.status_code == 415


async def test_auth_login_rejects_cross_origin(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/login",
            json={"password": PASSWORD},
            headers={"Origin": "http://evil.example"},
        )

    assert response.status_code == 403


async def test_auth_login_allows_same_origin_json(panel) -> None:
    _, _, base, _ = panel
    async with httpx.AsyncClient() as client:
        response = await client.post(
            base + "/api/auth/login",
            json={"password": PASSWORD},
            headers={"Origin": base},
        )

    assert response.status_code == 200


async def test_auth_setup_rejects_form_post(tmp_path: Path) -> None:
    """未设置密码时不能被第三方页面「抢先设置」面板密码。"""
    server, _, base, _ = await _start_panel(tmp_path, password=None)
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/auth/setup",
                content=(
                    b'{"password": "attacker-password-1", '
                    b'"confirm": "attacker-password-1"}'
                ),
                headers={"Content-Type": "text/plain"},
            )

        assert response.status_code == 415
        assert server.passwords.configured is False
    finally:
        await server.stop()


async def test_auth_setup_still_works_with_json_from_loopback(tmp_path: Path) -> None:
    """回归：前端用的是 JSON，正常初始化流程不受影响。"""
    server, _, base, _ = await _start_panel(tmp_path, password=None)
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/auth/setup",
                json={"password": "loopback-password-1", "confirm": "loopback-password-1"},
            )

        assert response.status_code == 200, response.text
        assert server.passwords.configured is True
    finally:
        await server.stop()


class _RecordingLogger(_NullLogger):
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str = "", *args, **kwargs) -> None:
        self.warnings.append(str(message))


async def _start_panel_with_host(tmp_path: Path, *, host: str) -> tuple[DashboardServer, _RecordingLogger]:
    config_path = tmp_path / "config.toml"
    config_path.write_text('version = "0.5.0"\n', encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("DeepSeek_APIKey=sk-super-secret\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    PanelPasswordStore(data_dir / "auth.json").set_password(PASSWORD)
    logger = _RecordingLogger()
    server = DashboardServer(
        plugin_name="dashboard",
        config=DashboardConfig(
            host=host, port=_free_port(), secure_cookies=False
        ),
        data_dir=data_dir,
        logger=logger,
        adapter=_FakeAdapter(),
        plugin_control=_FakeControl(tmp_path / "plugins_data"),
        config_path=config_path,
        env_path=env_path,
        backup_dir=tmp_path / "backup",
    )
    await server.start()
    return server, logger


async def test_non_loopback_panel_warns_about_plaintext_credentials(
    tmp_path: Path,
) -> None:
    """面板对网络开放且未启用 Secure Cookie 时必须给出启动告警。"""
    server, logger = await _start_panel_with_host(tmp_path, host="0.0.0.0")
    try:
        assert any("Secure Cookie" in message for message in logger.warnings)
    finally:
        await server.stop()


async def test_loopback_panel_does_not_warn(tmp_path: Path) -> None:
    server, logger = await _start_panel_with_host(tmp_path, host="127.0.0.1")
    try:
        assert logger.warnings == []
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 插件配置「原地生效」（bugfixes/feat(2) §6）
#
# 目标：保存 latency_probe_* 等运行期安全字段 → 立即生效、不重载插件、不中断 HTTP 服务；
# 绑定期字段（host/port/base_path）与安全类字段仍提示「需要重启 NeoBot」。
# ---------------------------------------------------------------------------


class _FakeConfigConsumer:
    """插件配置消费者替身：只记录 apply_config 收到的载荷。"""

    name = "dashboard"
    config_paths = ("plugin.dashboard",)

    def __init__(self, policies=(), *, fail: bool = False) -> None:
        self._policies = tuple(policies)
        self.fail = fail
        self.applied: list[dict] = []

    @property
    def hot_reload_policies(self):
        return self._policies

    async def apply_config(self, config) -> None:
        if self.fail:
            raise RuntimeError("注入的生效失败")
        self.applied.append(dict(config))


async def _plugin_config_revision(base: str, token: str) -> str:
    async with httpx.AsyncClient() as client:
        read = await client.get(
            base + "/api/plugins/dashboard/config", headers={"X-Token": token}
        )
    assert read.status_code == 200, read.text
    return read.json()["revision"]


async def _save_plugin_config(base: str, token: str, csrf: str, config: dict, *, reload: bool):
    revision = await _plugin_config_revision(base, token)
    async with httpx.AsyncClient() as client:
        return await client.post(
            base + "/api/plugins/dashboard/config",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"config": config, "reload": reload, "revision": revision},
        )


async def test_runtime_safe_plugin_config_applies_without_reload(panel) -> None:
    """运行期安全字段：保存即生效，且**不**触发整插件重载。"""
    from neobot_app.config.hot_reload import HotReloadRule

    _, control, base, _ = panel
    consumer = _FakeConfigConsumer(
        [HotReloadRule("plugin.dashboard.latency_probe_interval_seconds", True, "运行期安全")]
    )
    control.config_consumers["dashboard"] = consumer
    token, csrf = await _login(base)

    saved = await _save_plugin_config(
        base, token, csrf, {"latency_probe_interval_seconds": 120}, reload=True
    )

    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["applied"] is True
    assert "已生效" in body["message"] and "无需重启" in body["message"]
    assert consumer.applied, "运行期安全字段必须被喂给插件"
    assert consumer.applied[-1]["latency_probe_interval_seconds"] == 120
    assert body["changes"]["hot_reload_count"] == 1
    # 关键：绝不能走「整插件重载」——那会关闭 HTTP 服务并丢掉全部内存指标
    assert control.reload_calls == []


async def test_binding_plugin_config_still_requires_restart(panel) -> None:
    """绑定期字段（port）：不调用 apply_config，提示仍需重启。"""
    from neobot_app.config.hot_reload import HotReloadRule

    _, control, base, _ = panel
    consumer = _FakeConfigConsumer(
        [
            HotReloadRule("plugin.dashboard.port", False, "监听端口在启动时绑定"),
            HotReloadRule("plugin.dashboard.latency_probe_interval_seconds", True, "运行期安全"),
        ]
    )
    control.config_consumers["dashboard"] = consumer
    token, csrf = await _login(base)

    saved = await _save_plugin_config(base, token, csrf, {"port": 9999}, reload=True)

    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["applied"] is False
    assert "需要重启" in body["message"]
    assert consumer.applied == []
    assert control.reload_calls == []


async def test_apply_config_failure_keeps_old_config(panel) -> None:
    """apply_config 抛异常：不报 500、提示保留原配置、不改动任何状态。"""
    from neobot_app.config.hot_reload import HotReloadRule

    _, control, base, _ = panel
    consumer = _FakeConfigConsumer(
        [HotReloadRule("plugin.dashboard.log_buffer_size", True, "运行期安全")], fail=True
    )
    control.config_consumers["dashboard"] = consumer
    token, csrf = await _login(base)

    saved = await _save_plugin_config(base, token, csrf, {"log_buffer_size": 320}, reload=True)

    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["applied"] is False
    assert "已保留原配置" in body["message"] and "注入的生效失败" in body["message"]
    assert consumer.applied == []


async def test_plugin_without_consumer_keeps_restart_message(panel) -> None:
    """未声明消费者的插件：行为与改动前完全一致（提示需要重启）。"""
    _, control, base, _ = panel
    token, csrf = await _login(base)

    saved = await _save_plugin_config(base, token, csrf, {"log_buffer_size": 320}, reload=True)

    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["applied"] is False
    assert "需要重启 NeoBot" in body["message"]
    assert control.reload_calls == []


async def test_save_only_does_not_apply_runtime_fields(panel) -> None:
    """「仅保存配置」按钮（reload=false）：只落盘，不改变运行期行为。"""
    from neobot_app.config.hot_reload import HotReloadRule

    _, control, base, _ = panel
    consumer = _FakeConfigConsumer(
        [HotReloadRule("plugin.dashboard.log_buffer_size", True, "运行期安全")]
    )
    control.config_consumers["dashboard"] = consumer
    token, csrf = await _login(base)

    saved = await _save_plugin_config(base, token, csrf, {"log_buffer_size": 320}, reload=False)

    assert saved.status_code == 200, saved.text
    assert saved.json()["applied"] is False
    assert consumer.applied == []


async def test_save_surfaces_effective_message(panel) -> None:
    """回归：保存响应里的 message 必须是保存结论，不能被通用说明吞掉。"""
    _, control, base, _ = panel
    token, csrf = await _login(base)

    saved = await _save_plugin_config(base, token, csrf, {"log_buffer_size": 600}, reload=True)

    assert saved.status_code == 200, saved.text
    message = saved.json()["message"]
    assert message != "插件配置保存在插件数据目录，与插件代码和启停状态分离"
    assert "配置已保存" in message


class _FakeServices:
    """`_service(name)` 的最小替身：只实现 .get(name, default)。"""

    def __init__(self, mapping: dict) -> None:
        self._mapping = mapping

    def get(self, name: str, default=None):
        return self._mapping.get(name, default)


class _FakeStopSignal:
    def __init__(self) -> None:
        self.calls = 0

    def request(self) -> None:
        self.calls += 1


async def test_shutdown_requests_core_signal(tmp_path: Path) -> None:
    """正常路径：本机 + 有管理权限时触发核心停机信号，并立刻返回 200。

    立刻返回是刻意的——调用方（桌面端）拿到 200 后要按进程存活轮询等待，
    不能把「已请求」当成「已关闭」，所以响应文案必须说清是「已请求」。
    """
    signal = _FakeStopSignal()
    server, _, base, _ = await _start_panel(
        tmp_path, services=_FakeServices({"process_stop": signal})
    )
    try:
        token, csrf = await _login(base)
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/admin/shutdown",
                headers={"X-Token": token, "X-CSRF-Token": csrf},
            )
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert "已请求" in response.json()["message"]
        assert signal.calls == 1
    finally:
        await server.stop()


async def test_shutdown_coalesces_repeated_requests(tmp_path: Path) -> None:
    """重复请求由信号自己合并，端点不做去重也不报错。"""
    signal = _FakeStopSignal()
    server, _, base, _ = await _start_panel(
        tmp_path, services=_FakeServices({"process_stop": signal})
    )
    try:
        token, csrf = await _login(base)
        headers = {"X-Token": token, "X-CSRF-Token": csrf}
        async with httpx.AsyncClient() as client:
            first = await client.post(base + "/api/admin/shutdown", headers=headers)
            second = await client.post(base + "/api/admin/shutdown", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert signal.calls == 2
    finally:
        await server.stop()


async def test_shutdown_rejects_non_loopback(tmp_path: Path) -> None:
    """关闭入口只认本机：远端（含伪造 XFF）不能关停别人的进程。

    这是本次新增端点的关键安全边界——面板默认 0.0.0.0 对外开放，
    一个只靠 token 保护的「关停整个进程」入口等于远程 DoS。
    """
    signal = _FakeStopSignal()
    server, _, base, _ = await _start_panel(
        tmp_path, trust_proxy=True, services=_FakeServices({"process_stop": signal})
    )
    try:
        token, csrf = await _login(base)
        spoofed = {
            "X-Token": token,
            "X-CSRF-Token": csrf,
            # 可信代理把真实客户端追加在末尾；最左项是客户端自己编的
            "X-Forwarded-For": "127.0.0.1, 203.0.113.9",
        }
        async with httpx.AsyncClient() as client:
            response = await client.post(base + "/api/admin/shutdown", headers=spoofed)
        assert response.status_code == 403, response.text
        assert signal.calls == 0, "远端请求不能触发停机"
    finally:
        await server.stop()


async def test_shutdown_reports_unavailable_without_signal(tmp_path: Path) -> None:
    """旧装配里没有 `process_stop` 服务：给 503 与可读文案，而不是 500。"""
    server, _, base, _ = await _start_panel(tmp_path, services=_FakeServices({}))
    try:
        token, csrf = await _login(base)
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/admin/shutdown",
                headers={"X-Token": token, "X-CSRF-Token": csrf},
            )
        assert response.status_code == 503, response.text
        assert "不可用" in response.json()["error"]
    finally:
        await server.stop()



# ── 快捷部署菜单 ─────────────────────────────────────────────────


async def test_deploy_status_reports_steps_and_official_defaults(panel) -> None:
    """部署状态：四项必填逐条判出 done/缺失，并给出官方扫码/手动配置状态。"""
    _, _, base, _ = panel
    token, _csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/deploy/status", headers={"X-Token": token})

    assert response.status_code == 200, response.text
    payload = response.json()
    steps = {step["key"]: step for step in payload["steps"]}
    assert set(steps) == {"bot_identity", "persona", "platform_key", "official", "admin"}
    # 必填 / 选填要能区分开：ready 只由必填项决定
    required = {key for key, step in steps.items() if step["required"]}
    assert required == {"bot_identity", "persona", "platform_key", "official"}
    assert steps["admin"]["required"] is False
    # 测试用面板里 .env 已有 DeepSeek_APIKey，所以平台密钥这项应当是完成的
    assert steps["platform_key"]["done"] is True
    # 一个都没配的项：身份 / 人设 / 官方机器人
    assert steps["bot_identity"]["done"] is False
    assert steps["persona"]["done"] is False
    assert steps["official"]["done"] is False
    assert payload["ready"] is False
    official = payload["official"]
    assert official["mode"] == "official"
    assert official["app_id"] == ""
    assert official["secret_set"] is False
    assert official["bound"] is False
    assert official["done"] is False
    assert official["bind"]["phase"] == "idle"
    # 出厂占位不算配好：account 默认就是 '0'，人设默认是示例文案
    assert payload["values"]["bot_account"] in ("", "0")
    assert payload["defaults"]["bot_account"] == "0"

    onebot = payload["onebot"]
    # 预留接口：装 NapCat Desktop 后由它自动建连接，现在必须报「不可用 + 原因」
    assert onebot["auto_connect"]["available"] is False
    assert onebot["auto_connect"]["reason"]
    # 配置里没有 [adapter] 段 -> 回落到默认监听 0.0.0.0:8080
    assert onebot["host"] == "0.0.0.0"
    assert onebot["port"] == 8080
    assert onebot["url_local"] == "ws://127.0.0.1:8080"
    assert onebot["url_lan"].startswith("ws://") and onebot["url_lan"].endswith(":8080")
    # 未配 token 又对外监听：必须给出安全告警（而不是静默）
    assert onebot["token_enabled"] is False
    assert onebot["warning"]


async def test_deploy_generate_token_writes_and_reenables(panel) -> None:
    """生成 token：写入 [adapter] 并让适配器按新 token 重连，状态随之变为已启用。"""
    _, _, base, config_path = panel
    token, csrf = await _login(base)
    headers = {"X-Token": token, "X-CSRF-Token": csrf}

    async with httpx.AsyncClient() as client:
        before = await client.get(base + "/api/deploy/status", headers={"X-Token": token})
        generated = await client.post(
            base + "/api/deploy/onebot-token",
            headers=headers,
            json={"revision": before.json()["revision"]},
        )

    assert generated.status_code == 200, generated.text
    payload = generated.json()
    assert payload["ok"] is True
    new_token = payload["token"]
    assert isinstance(new_token, str) and len(new_token) >= 20

    # 落盘：配置里出现同一个 token（NapCat 侧要填的就是它）
    written = config_path.read_text(encoding="utf-8")
    assert new_token in written

    # 测试用面板没有注入宿主重载入口（host_commands），所以这一步必然没生效 ——
    # 端点必须**如实**说「需重启后生效」，而不是假装已生效。
    assert payload["applied"] is False
    assert "重启" in payload["message"]


async def test_deploy_status_reads_effective_onebot_settings(tmp_path) -> None:
    """OneBot 的地址/端口/token 取**运行中配置**的生效值（NapCat 侧照抄这两样）。"""
    from types import SimpleNamespace

    class _Services:
        def __init__(self, mapping: dict) -> None:
            self._mapping = mapping

        def get(self, name: str, default: object = None) -> object:
            return self._mapping.get(name, default)

    config = SimpleNamespace(
        bot=SimpleNamespace(
            account="10001",
            nick_name="玄天",
            bot_data="你是群里的老群友「玄天」，说话简短。",
            alias_name=["玄天"],
        ),
        chat=SimpleNamespace(admin_accounts=["10002"], group_chat_chance=0.3),
        adapter=SimpleNamespace(
            mode="official",
            qq_appid="100000003",
            qq_client_secret="secret-value",
            reverse_ws_host="127.0.0.1",
            reverse_ws_port=8091,
            reverse_ws_access_token="fixed-token",
        ),
    )
    server, _, base, _ = await _start_panel(tmp_path, services=_Services({"config": config}))
    try:
        token, _csrf = await _login(base)
        async with httpx.AsyncClient() as client:
            response = await client.get(base + "/api/deploy/status", headers={"X-Token": token})

        assert response.status_code == 200, response.text
        payload = response.json()
        steps = {step["key"]: step for step in payload["steps"]}
        assert steps["bot_identity"]["done"] is True
        assert steps["persona"]["done"] is True
        assert steps["admin"]["done"] is True
        assert steps["official"]["done"] is True
        # 测试面板的 .env 里有 DeepSeek_APIKey -> 必填项齐全
        assert payload["ready"] is True
        assert payload["official"]["app_id"] == "100000003"
        assert payload["official"]["secret_set"] is True
        assert payload["official"]["mode"] == "official"
        assert payload["values"]["bot_data"].startswith("你是群里的老群友")
        assert payload["values"]["group_chat_chance"] == 0.3

        onebot = payload["onebot"]
        assert onebot["host"] == "127.0.0.1"
        assert onebot["port"] == 8091
        assert onebot["token"] == "fixed-token"
        assert onebot["url_local"] == "ws://127.0.0.1:8091"
        # 回环地址 + 有 token：不该报安全告警
        assert onebot["warning"] is None
    finally:
        await server.stop()


async def test_deploy_official_bind_switches_mode(panel) -> None:
    """扫码按钮：写入官方模式并尝试热重载；测试面板没有宿主重载入口时如实提示需重启。"""
    _, _, base, config_path = panel
    token, csrf = await _login(base)
    async with httpx.AsyncClient() as client:
        before = await client.get(base + "/api/deploy/status", headers={"X-Token": token})
        revision = before.json()["revision"]
        response = await client.post(
            base + "/api/deploy/official-bind",
            headers={"X-Token": token, "X-CSRF-Token": csrf},
            json={"revision": revision},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["official"]["mode"] == "official"
    assert payload["applied"] is False
    assert "重载" in payload["message"] or "重启" in payload["message"]

    written = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert written["adapter"]["mode"] == "official"


async def test_deploy_generate_token_requires_manage(tmp_path, monkeypatch) -> None:
    """写操作要 manage 权限：面板关闭管理功能时直接 403。"""
    from tests.modules.builtin_plugins.test_dashboard_api import _start_panel

    server, _, base, _ = await _start_panel(tmp_path)
    try:
        token, csrf = await _login(base)
        # manage_plugins 是只读属性（读面板配置），所以改类属性来模拟「已禁用管理」；
        # monkeypatch 会在用例结束后还原。
        monkeypatch.setattr(
            type(server), "manage_plugins", property(lambda self: False), raising=True
        )
        async with httpx.AsyncClient() as client:
            response = await client.post(
                base + "/api/deploy/onebot-token",
                headers={"X-Token": token, "X-CSRF-Token": csrf},
                json={},
            )
        assert response.status_code == 403
    finally:
        await server.stop()

# ── 模型/凭据变更后的「仍需重启」提示（issue #75）────────────────


def test_model_change_appends_restart_hint(monkeypatch) -> None:
    """机制：模型/凭据变更且**存在缺口**时，必须追加「仍需重启」。

    分类表把 `models` 整体标成可热重载，所以 `needs_restart_count` 恒为 0 ——
    不额外补一句，面板就会声称「0 项需重启」，而实际仍有组件在用启动期的 provider。
    生产清单经审计后已清空，所以这里**打桩**一个缺口来验证机制本身：
    以后再有组件忘了接热重载，把它写回 `MODEL_RELOAD_GAPS` 即可重新提示。
    """
    from neobot_app.runtime import provider_reload

    monkeypatch.setattr(
        provider_reload, "MODEL_RELOAD_GAPS", ("示例组件（未接热重载）",)
    )
    from neobot_app.builtin_plugins.dashboard.api import _append_model_reload_hint

    message, gaps = _append_model_reload_hint(
        "配置已热重载：3 项已生效，0 项需重启",
        {"models.registry[0].model_name": "another-model"},
    )

    assert "重启" in message
    assert "示例组件" in message
    assert gaps == ["示例组件（未接热重载）"]


def test_env_change_also_appends_restart_hint(monkeypatch) -> None:
    """平台凭据（`.env`）同样算模型类变更。"""
    from neobot_app.runtime import provider_reload

    monkeypatch.setattr(provider_reload, "MODEL_RELOAD_GAPS", ("示例组件",))
    from neobot_app.builtin_plugins.dashboard.api import _append_model_reload_hint

    _message, gaps = _append_model_reload_hint("配置已重载", {"env": {}})

    assert gaps


def test_unrelated_change_keeps_message_untouched(monkeypatch) -> None:
    """与模型无关的改动不该背这口锅：文案保持原样。"""
    from neobot_app.runtime import provider_reload

    monkeypatch.setattr(provider_reload, "MODEL_RELOAD_GAPS", ("示例组件",))
    from neobot_app.builtin_plugins.dashboard.api import _append_model_reload_hint

    message, gaps = _append_model_reload_hint(
        "配置已热重载：1 项已生效，0 项需重启",
        {"chat.group_chat_chance": 0.3},
    )

    assert gaps == []
    assert message.endswith("0 项需重启")


def test_chat_flow_key_splits_only_first_colon_for_openid() -> None:
    """官方 openid 可能含分隔符：只按第一个冒号切 kind:id，其余原样留给会话 ID。"""
    from neobot_app.builtin_plugins.dashboard.api_parts.chat_flows import ChatFlowsMixin

    assert ChatFlowsMixin._split_pipeline_key("group:A1B2:C3D4E5F6") == ("group", "A1B2:C3D4E5F6")
    assert ChatFlowsMixin._split_pipeline_key("private:2F1B3C4D5E6F") == (
        "private",
        "2F1B3C4D5E6F",
    )
    assert ChatFlowsMixin._split_pipeline_key("group:", {"conversation_id": "backup"}) == (
        "group",
        "backup",
    )


def test_no_gaps_means_no_restart_hint() -> None:
    """审计后清单为空：模型变更不再多嘴「需重启」，提示随缺口出现 / 消失。"""
    from neobot_app.builtin_plugins.dashboard.api import _append_model_reload_hint
    from neobot_app.runtime.provider_reload import MODEL_RELOAD_GAPS

    assert MODEL_RELOAD_GAPS == (), "缺口清空后才该为空；新发现缺口请写回清单"
    message, gaps = _append_model_reload_hint(
        "配置已热重载：2 项已生效，0 项需重启", {"models.registry[0].x": 1}
    )

    assert gaps == []
    assert message.endswith("0 项需重启")


async def test_check_updates_reports_failures_instead_of_latest(panel) -> None:
    """全部检查都失败时不能说「全部插件均为最新」（issue #257 的误判来源）。"""
    from neobot_modloader import PluginUpdateCheck

    server, control, base, _ = panel

    async def failing_check_updates():
        return [
            PluginUpdateCheck(
                name="demo",
                current_version="1.0.0",
                status="error",
                error="下载失败: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed",
            )
        ]

    control.check_updates = failing_check_updates
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/plugins/check-updates", headers={"X-Token": token})

    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] == 0
    assert "1 个插件检查更新失败" in payload["message"]
    assert "CERTIFICATE_VERIFY_FAILED" in payload["message"]


async def test_check_updates_reports_unknown_and_partial_success(panel) -> None:
    """unknown 也算检查失败；部分成功时「可更新」不能被吞掉。"""
    from neobot_modloader import PluginUpdateCheck

    server, control, base, _ = panel

    async def partial_check_updates():
        return [
            PluginUpdateCheck(
                name="demo", current_version="1.0.0", remote_version="1.1.0", status="available"
            ),
            PluginUpdateCheck(
                name="demo2",
                current_version="1.0.0",
                status="unknown",
                error="远端 plugin.toml 缺少 version",
            ),
        ]

    control.check_updates = partial_check_updates
    token, _ = await _login(base)
    async with httpx.AsyncClient() as client:
        response = await client.get(base + "/api/plugins/check-updates", headers={"X-Token": token})

    payload = response.json()
    assert payload["available"] == 1
    assert "1 个插件可更新" in payload["message"]
    assert "1 个插件检查更新失败" in payload["message"]
    assert "缺少 version" in payload["message"]
