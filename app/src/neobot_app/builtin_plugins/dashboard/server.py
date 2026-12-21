"""网页面板 HTTP 服务：路由、鉴权中间件与静态资源。

与旧内置控制台不同，本面板是官方插件：配置来自插件数据目录的 config.toml
（``plugins_data/dashboard/config.toml``，见 DashboardConfig），
默认监听 0.0.0.0:9981（对网络开放），可通过 host/port/base_path 调整，
并用 allowed_ips 把可访问的**来源 IP** 收敛到白名单（回环地址始终放行）。
"""

from __future__ import annotations

import asyncio
import time
import tomllib
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from neobot_adapter.utils.net import is_loopback_host
from neobot_app.panel_auth import get_panel_password_store

from . import system as system_module
from .api import DashboardApi, _json_error
from .api_parts.magpie import MagpieControl
from .bilibili_login import BilibiliQrLoginFlow
from .qqbot_panel import QQBotPageExtension
from .config import DashboardConfig
from .config_manager import BotConfigManager, EnvFileManager
from .magpie_proxy import MagpiePageProxy, is_magpie_page_path
from .metrics import Metrics, latency_sample_capacity
from .security import (
    IpAllowList,
    LoginLimiter,
    SessionStore,
    build_ip_allow_list,
    client_ip,
    is_loopback,
    secrets_equal,
)
from .web_extension import extension_metadata, extension_request_permission

COOKIE_NAME = "neobot_dashboard_session"
_STATIC_DIR = Path(__file__).resolve().parent / "web"
_INDEX_FILE = _STATIC_DIR / "index.html"
_API_PREFIX = "/api/"
_PORT_SEARCH_LIMIT = 10
#: 白名单拒绝日志的去重窗口（秒）
_DENIED_LOG_INTERVAL = 300.0

#: 白名单不拦的健康检查端点：反向代理/监控常从白名单外的机器探活
_ALLOW_LIST_EXEMPT_PATHS = frozenset({"/healthz"})

#: 建立会话之前就要改状态、因而拿不到 CSRF token 的端点（需要额外跨站防护）
_PRE_SESSION_STATE_CHANGE_PATHS = frozenset({"/api/auth/login", "/api/auth/setup"})


def _bound_access_url(host: str, port: int, base_path: str) -> str:
    """把实际监听地址转换为本机可访问 URL，不把通配地址当成访问地址。"""
    host = host.strip("[]")
    try:
        address = ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_unspecified:
            host = "::1" if address.version == 6 else "127.0.0.1"
    if ":" in host:
        host = f"[{host.replace('%', '%25')}]"
    return f"http://{host}:{port}{base_path}/"


def _cross_site_guard(request: web.Request, *, trust_proxy: bool = False) -> web.Response | None:
    """登录/首次设置密码的跨站防护。

    这两个端点在建立会话之前，没有 CSRF token 可用，因此改用两条与浏览器行为
    绑定的约束：

    1. 请求体必须是 ``application/json`` —— 跨站表单只能发
       ``application/x-www-form-urlencoded`` / ``multipart/form-data`` /
       ``text/plain``，而 aiohttp 的 ``request.json()`` 并不校验 Content-Type，
       所以「text/plain 表单伪造 JSON 体」这类 CSRF 由这条拦住；
    2. 若带 ``Origin``，其主机必须与请求 ``Host`` 同源。

    反向代理部署下浏览器地址栏是公网域名，而到达这里的 ``Host`` 可能是
    ``127.0.0.1:9981``（nginx 默认不改写 Host），只比 Host 会让「经 HTTPS 反向
    代理访问」的用户永远登录不上。因此开启 ``trust_proxy_headers`` 时，
    额外接受 ``X-Forwarded-Host``（由代理写入、客户端无法控制）。

    返回非 None 表示应当直接以该响应拒绝请求。
    """
    content_type = (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().casefold()
    if content_type != "application/json":
        return _json_error("该接口只接受 application/json 请求", status=415)

    origin = request.headers.get("Origin")
    if origin:
        origin_host = (urlparse(origin).netloc or "").casefold()
        accepted = {(request.headers.get("Host") or "").casefold()}
        if trust_proxy:
            for value in (request.headers.get("X-Forwarded-Host") or "").split(","):
                candidate = value.strip().casefold()
                if candidate:
                    accepted.add(candidate)
        accepted.discard("")
        if origin_host and accepted and origin_host not in accepted:
            return _json_error("跨站请求已被拒绝", status=403)
    return None


class DashboardServer:
    """面板服务主体。"""

    version = "1.0.0"

    def __init__(
        self,
        *,
        plugin_name: str,
        config: DashboardConfig,
        data_dir: Path,
        logger: Any,
        adapter: Any = None,
        plugin_control: Any = None,
        services: Any = None,
        config_path: Path,
        env_path: Path,
        backup_dir: Path,
        host_commands: Any = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.config = config
        self.data_dir = Path(data_dir)
        self.logger = logger
        self.adapter = adapter
        self.plugin_control = plugin_control
        self.services = services
        self.host_commands = host_commands

        self.base_path = config.prefix
        self._manage_plugins = bool(config.manage_plugins)
        self._allow_remote_manage = bool(config.allow_remote_manage)
        self.secure_cookies = bool(config.secure_cookies)
        self.trust_proxy = bool(config.trust_proxy_headers)

        # 来源 IP 白名单（请求期判定，保存后原地生效；见 apply_runtime_config）
        self.ip_allow_list: IpAllowList = build_ip_allow_list(config.allowed_ips)
        self._warn_invalid_allow_entries(self.ip_allow_list)
        #: 拒绝日志去重：ip -> 上次记录时间戳（避免公网扫描把日志刷爆）
        self._denied_logged: dict[str, float] = {}

        self.sessions = SessionStore(timeout_seconds=config.session_timeout_minutes * 60)
        self.limiter = LoginLimiter(
            max_failures=config.login_max_failures,
            window_seconds=float(config.login_rate_limit_window_seconds),
        )
        self.passwords = get_panel_password_store(self.data_dir / "auth.json")

        # 延迟样本容量按实际采样间隔推导（间隔可在运行期热更新，探针循环会同步刷新）
        probe_interval = float(config.latency_probe_interval_seconds or 0)
        if probe_interval <= 0:
            probe_interval = float(config.latency_probe_idle_seconds or 0)
        self.metrics = Metrics(
            data_dir=self.data_dir,
            history_max_days=config.history_max_days,
            log_buffer_size=config.log_buffer_size,
            latency_samples=latency_sample_capacity(probe_interval),
            logger=logger,
        )
        self.config_manager = BotConfigManager(config_path=config_path, backup_dir=backup_dir, logger=logger)
        self.env_manager = EnvFileManager(env_path=env_path, backup_dir=backup_dir, logger=logger)
        self.magpie = MagpieControl(self.data_dir, config.magpie_web_port)
        self.api = DashboardApi(console=self)
        self._magpie_page_proxy = MagpiePageProxy(self)
        self.bilibili_login = BilibiliQrLoginFlow(lambda: self.api._service("bilibili_service"))

        self._config_cache: dict[str, Any] = {}
        self._config_cache_key: tuple[int, int] | None = None
        self._started_at = time.time()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        #: 运行期安全字段的最新配置快照（由插件配置消费者原地刷新；绑定期/安全类字段仍看 self.config）
        self.runtime_config: DashboardConfig = config
        self._bot_cache: dict[str, Any] = {}
        self._bot_cache_at = 0.0
        self._bot_cache_connected: bool | None = None
        self._bot_lock = asyncio.Lock()
        #: 依赖面板的插件注册进来的 HTTP 扩展（星舰游戏等）
        self._extensions: dict[str, Any] = {}
        self.public_url: str | None = None
        self.bound_port: int | None = None

    # ------------------------------------------------------------------
    # HTTP 扩展点（供依赖面板的插件挂载页面与接口）
    # ------------------------------------------------------------------

    def register_extension(self, name: str, extension: Any) -> str:
        """注册一个 HTTP 扩展，返回它挂载的路径前缀。"""
        key = str(name or "").strip()
        if not key:
            raise ValueError("扩展名不能为空")
        prefixes = tuple(str(item) for item in (getattr(extension, "prefixes", ()) or ()))
        if not prefixes:
            raise ValueError(f"扩展 {key} 没有声明任何路径前缀")
        for prefix in prefixes:
            if not prefix.startswith("/"):
                raise ValueError(f"扩展 {key} 的路径前缀必须以 / 开头: {prefix!r}")
        self._extensions[key] = extension
        self.logger.info(f"面板 HTTP 扩展已注册: {key} -> {', '.join(prefixes)}")
        return prefixes[0]

    def unregister_extension(self, name: str) -> bool:
        removed = self._extensions.pop(str(name or ""), None)
        if removed is not None:
            self.logger.info(f"面板 HTTP 扩展已注销: {name}")
        return removed is not None

    def web_extensions(self) -> list[Any]:
        return list(self._extensions.values())

    def describe_extensions(self) -> list[dict[str, Any]]:
        return [extension_metadata(item) for item in self._extensions.values()]

    def _extension_for(self, path: str) -> Any | None:
        for extension in self._extensions.values():
            for prefix in getattr(extension, "prefixes", ()) or ():
                prefix = str(prefix)
                if path == prefix or path.startswith(prefix + "/"):
                    return extension
        return None

    def _extension_requires_auth(self, path: str) -> bool:
        for extension in self._extensions.values():
            for prefix in getattr(extension, "auth_prefixes", ()) or ():
                prefix = str(prefix)
                if path == prefix or path.startswith(prefix + "/"):
                    return True
        return False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def uptime_seconds(self) -> int:
        return int(max(0.0, time.time() - self._started_at))

    def _live_config(self) -> dict[str, Any]:
        """插件配置文件的最新内容（按 mtime 缓存）。

        manage_plugins / allow_remote_manage 这类开关改了不该把管理员锁在外面，
        所以每次读取都看一眼配置文件；其余字段仍以插件加载时的快照为准。
        """
        path = self.data_dir / "config.toml"
        try:
            stat = path.stat()
        except OSError:
            return {}
        key = (stat.st_mtime_ns, stat.st_size)
        if key != self._config_cache_key:
            try:
                with path.open("rb") as handle:
                    data = tomllib.load(handle)
            except Exception:
                data = {}
            self._config_cache = data if isinstance(data, dict) else {}
            self._config_cache_key = key
        return self._config_cache

    @property
    def manage_plugins(self) -> bool:
        return bool(self._live_config().get("manage_plugins", self._manage_plugins))

    @property
    def allow_remote_manage(self) -> bool:
        return bool(self._live_config().get("allow_remote_manage", self._allow_remote_manage))

    async def start(self) -> str | None:
        # 机器人通道页是面板自己的自包含页面（不经 React 构建），随面板启动挂载。
        # 测试会用 object.__new__ 造只带少量属性的 server 直接验证端口逻辑，
        # 这里补一次空扩展表，避免与启动地址测试的构造方式耦合。
        if not hasattr(self, "_extensions"):
            self._extensions = {}
        self.register_extension("qqbot", QQBotPageExtension())
        app = self._make_app()
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
        await runner.setup()
        last_error: OSError | None = None
        bound_site: web.TCPSite | None = None
        for offset in range(_PORT_SEARCH_LIMIT):
            candidate = self.config.port + offset
            if candidate > 65535:
                break
            site = web.TCPSite(runner, host=self.config.host, port=candidate)
            try:
                await site.start()
            except OSError as exc:
                last_error = exc
                continue
            bound_site = site
            break
        if bound_site is None:
            await runner.cleanup()
            raise OSError(f"面板从端口 {self.config.port} 起未找到可用监听端口: {last_error}")
        addresses = runner.addresses
        if not addresses:
            await runner.cleanup()
            raise OSError("网页面板未建立监听，无法发布访问地址")
        # host=localhost/None 可能同时绑定两个地址；选择一个确实绑定的地址。
        # 端口 0 的程序化装配由系统分配端口，必须从 socket 结果读取。
        address = next((item for item in addresses if ":" not in str(item[0])), addresses[0])
        bound_host, port = str(address[0]), int(address[1])
        if len(address) > 3 and address[3] and ":" in bound_host and "%" not in bound_host:
            # IPv6 link-local 地址需要 zone；getsockname 把它放在四元组 scope_id 中。
            zone = self.config.host.strip("[]").partition("%")[2] or str(address[3])
            bound_host = f"{bound_host}%{zone}"
        self._runner = runner
        self._site = bound_site
        self.bound_port = port
        self.public_url = _bound_access_url(bound_host, port, self.base_path or "")
        if self.config.port and port != self.config.port:
            self.logger.warning(f"面板端口 {self.config.port} 被占用，已改用 {port}；请同步修改 dashboard.port")
        self.logger.info(
            "网页面板已启动",
            url=self.public_url,
            local_url=self.public_url,
            listen_host=self.config.host,
            password_configured=self.passwords.configured,
        )
        # 二维码在页面内直接用 SVG 渲染；打印页面地址方便从日志直接打开扫码
        self.logger.info(
            f"机器人通道页已就绪: {self.public_url}qqbot/（QQ 官方机器人扫码绑定二维码显示在此页）"
        )
        if not self.passwords.configured:
            self.logger.warning(
                "网页面板尚未设置登录密码：此时不允许外网访问。"
                "请在本机打开面板按提示设置密码，或由超级管理员在 QQ 私聊发送 /set_password 设置"
            )
        elif not is_loopback_host(self.config.host) and not self.secure_cookies:
            # 默认 host=0.0.0.0 是「对网络开放」：面板已有登录与 CSRF，但纯 HTTP 下
            # 登录凭据与 Cookie 可被同网段嗅探，这里每次启动都提醒一次。
            self.logger.warning(
                f"网页面板监听 {self.config.host}（对网络开放）且未启用 Secure Cookie："
                "HTTP 明文下登录凭据可能被同网段嗅探。仅本机使用请把 dashboard.host 改为 127.0.0.1；"
                "跨机/公网访问请经 HTTPS 反向代理，并在确认 HTTPS 生效后把 dashboard.secure_cookies 设为 true"
            )
        if hasattr(self, "magpie"):
            from neobot_app.magpie.catalog import register_manager

            register_manager(self.magpie.manager)
            await self.magpie.manager.restore()
            if self.magpie.manager.running:
                await self.api._reload_config(extra_changed_paths=("env",))
        return self.public_url

    async def stop(self) -> None:
        try:
            await self.bilibili_login.close()
        except Exception as exc:
            self.logger.warning(f"B站扫码登录任务关闭失败: {exc}")
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as exc:
                self.logger.warning(f"网页面板关闭失败: {exc}")
        self._runner = None
        self._site = None
        self.public_url = None
        self.bound_port = None
        if hasattr(self, "magpie"):
            from neobot_app.magpie.catalog import register_manager

            register_manager(None)
            await self.magpie.close()
        if hasattr(self, "_magpie_page_proxy"):
            await self._magpie_page_proxy.close()
        self.metrics.flush()

    # ------------------------------------------------------------------
    # 应用装配
    # ------------------------------------------------------------------

    def _make_app(self) -> web.Application:
        app = web.Application(
            middlewares=[self._error_middleware, self._auth_middleware],
            client_max_size=2 * 1024 * 1024,
        )
        app.on_response_prepare.append(self._security_headers)

        self._route(app, "GET", "/robots.txt", self._robots)
        self._route(app, "HEAD", "/robots.txt", self._robots)
        self._route(app, "GET", "/healthz", self._healthz)
        self._route(app, "GET", "/api/auth/status", self.api.auth_status)
        self._route(app, "POST", "/api/auth/setup", self.api.auth_setup)
        self._route(app, "POST", "/api/auth/login", self.api.auth_login)
        self._route(app, "POST", "/api/auth/logout", self.api.auth_logout)
        self._route(app, "POST", "/api/auth/password", self.api.auth_password)
        self._route(app, "GET", "/api/auth/me", self.api.auth_me)

        self._route(app, "GET", "/api/overview", self.api.overview)
        self._route(app, "GET", "/api/system", self.api.system)
        self._route(app, "GET", "/api/bots", self.api.bots)
        self._route(app, "GET", "/api/bot/detail", self.api.bot_detail)
        self._route(app, "GET", "/api/series/messages", self.api.series_messages)
        self._route(app, "GET", "/api/series/latency", self.api.series_latency)
        self._route(app, "GET", "/api/stats/api-calls", self.api.stats_api_calls)
        self._route(app, "GET", "/api/stats/active-users", self.api.stats_active_users)
        self._route(app, "GET", "/api/stats/usage", self.api.stats_usage)
        self._route(app, "GET", "/api/stats/usage/records", self.api.stats_usage_records)
        self._route(app, "GET", "/api/series/usage", self.api.series_usage)
        # spec(4) Part A：可脚本化的消耗计费
        self._route(app, "GET", "/api/config/billing", self.api.config_billing)
        self._route(app, "POST", "/api/config/billing/reload", self.api.config_billing_reload)
        self._route(app, "POST", "/api/config/billing/preview", self.api.config_billing_preview)
        # 快捷部署菜单：新手引导 + OneBot 连接信息（NapCat 侧要填的地址与 token）
        self._route(app, "GET", "/api/deploy/status", self.api.deploy_status)
        self._route(app, "POST", "/api/deploy/official-bind", self.api.deploy_official_bind)
        self._route(app, "POST", "/api/deploy/onebot-token", self.api.deploy_generate_token)
        self._route(app, "GET", "/api/logs", self.api.logs)
        self._route(app, "GET", "/api/tasks", self.api.tasks)
        self._route(app, "GET", "/api/services", self.api.services)

        self._route(app, "GET", "/api/plugins", self.api.plugins)
        self._route(app, "POST", "/api/plugins/install", self.api.plugins_install)
        self._route(app, "GET", "/api/plugins/probe", self.api.plugins_probe)
        self._route(app, "POST", "/api/plugins/proxy", self.api.plugins_proxy_save)
        self._route(app, "GET", "/api/plugins/check-updates", self.api.plugins_check_updates)
        self._route(app, "POST", "/api/plugins/{name}/toggle", self.api.plugin_toggle)
        self._route(app, "POST", "/api/plugins/{name}/reload", self.api.plugin_reload)
        self._route(app, "POST", "/api/plugins/{name}/update", self.api.plugin_update)
        self._route(app, "POST", "/api/plugins/{name}/uninstall", self.api.plugin_uninstall)
        self._route(app, "GET", "/api/plugins/{name}/config", self.api.plugin_config_get)
        self._route(app, "POST", "/api/plugins/{name}/config", self.api.plugin_config_save)
        self._route(app, "GET", "/api/plugins/{name}/surface", self.api.plugin_surface_get)
        self._route(app, "POST", "/api/plugins/{name}/actions/{action}", self.api.plugin_action_call)
        self._route(app, "GET", "/api/plugins/{name}/views", self.api.plugin_views_get)
        self._route(app, "GET", "/plugins-ui/{name}/{view}/", self.api.plugin_view_asset)
        self._route(app, "GET", "/plugins-ui/{name}/{view}/{asset:.*}", self.api.plugin_view_asset)

        self._route(app, "GET", "/api/config", self.api.config_get)
        self._route(app, "POST", "/api/config", self.api.config_save)
        self._route(app, "POST", "/api/config/validate", self.api.config_validate)
        self._route(app, "POST", "/api/config/reload", self.api.config_reload)
        for action in (
            "status",
            "catalog",
            "check-update",
            "open",
            "install",
            "upgrade",
            "cancel",
            "start",
            "stop",
        ):
            method = "GET" if action in ("status", "catalog", "check-update") else "POST"
            self._route(app, method, f"/api/magpie/{action}", self.api.magpie_action)
        self._route(app, "GET", "/api/config/models", self.api.config_models)
        self._route(app, "POST", "/api/config/models/library", self.api.models_library_save)
        self._route(app, "POST", "/api/config/models/assignments", self.api.models_assignments_save)
        self._route(app, "POST", "/api/config/models/test", self.api.models_test)
        self._route(app, "POST", "/api/config/models/provider-models", self.api.models_provider_models)
        self._route(app, "GET", "/api/config/env", self.api.env_get)
        self._route(app, "POST", "/api/config/env", self.api.env_save)
        self._route(app, "POST", "/api/config/env/platform", self.api.env_platform_add)
        self._route(app, "GET", "/api/analysis/prompts", self.api.analysis_prompts)
        self._route(app, "GET", "/api/prompts", self.api.prompts)
        self._route(app, "POST", "/api/prompts/preview", self.api.prompts_preview)
        self._route(app, "POST", "/api/prompts/save", self.api.prompts_save)
        self._route(app, "POST", "/api/prompts/reset", self.api.prompts_reset)
        self._route(app, "GET", "/api/chat-flows", self.api.chat_flows)
        self._route(app, "GET", "/api/chat-flows/detail", self.api.chat_flow_detail)
        self._route(app, "GET", "/api/chat-flows/prompts", self.api.chat_flow_prompts)
        self._route(app, "GET", "/api/chat-flows/prompt", self.api.chat_flow_prompt)
        self._route(app, "POST", "/api/chat-flows/prompts/clear", self.api.chat_flow_prompts_clear)
        # ── 档案管理（features/spec(2)）──
        self._route(app, "GET", "/api/archives", self.api.archives)
        self._route(app, "GET", "/api/archives/over-limit", self.api.archives_over_limit)
        self._route(app, "GET", "/api/archives/items", self.api.archive_items)
        self._route(app, "GET", "/api/archives/item", self.api.archive_item)
        self._route(app, "PUT", "/api/archives/item", self.api.archive_update)
        self._route(app, "DELETE", "/api/archives/item", self.api.archive_delete)
        # ── AI 压缩（features/spec(4) Part C）──
        self._route(app, "POST", "/api/archives/summarize", self.api.archives_summarize_start)
        self._route(app, "GET", "/api/archives/summarize", self.api.archives_summarize_status)
        self._route(
            app,
            "POST",
            "/api/archives/summarize/over-limit",
            self.api.archives_summarize_over_limit,
        )
        self._route(app, "GET", "/api/archives/snapshots", self.api.archives_snapshots)
        self._route(app, "GET", "/api/archives/snapshot", self.api.archives_snapshot)
        self._route(app, "GET", "/api/scheduled-tasks", self.api.scheduled_tasks)
        self._route(app, "POST", "/api/scheduled-tasks/action", self.api.scheduled_tasks_action)
        self._route(app, "GET", "/api/admin/power", self.api.power_status)
        self._route(app, "POST", "/api/admin/standby", self.api.admin_standby)
        self._route(app, "POST", "/api/admin/resume", self.api.admin_resume)
        self._route(app, "POST", "/api/admin/reboot", self.api.admin_reboot)
        self._route(app, "POST", "/api/admin/standby/onebot", self.api.admin_standby_onebot)
        self._route(app, "POST", "/api/admin/restart", self.api.admin_restart)
        self._route(app, "POST", "/api/admin/shutdown", self.api.admin_shutdown)

        # B站扫码登录：轻量独立页（不改 React 构建），接口走 /api 鉴权。
        self._route(app, "GET", "/bilibili/login", self.api.bilibili_login_page)
        self._route(app, "GET", "/bilibili/login.js", self.api.bilibili_login_script)
        self._route(app, "GET", "/api/bilibili/login/status", self.api.bilibili_login_status)
        self._route(app, "POST", "/api/bilibili/login/start", self.api.bilibili_login_start)

        # 机器人通道（OneBot / QQ 官方）：状态、热切换与官方扫码重新绑定。
        self._route(app, "GET", "/api/qqbot/status", self.api.qqbot_status)
        self._route(app, "POST", "/api/qqbot/switch", self.api.qqbot_switch)
        self._route(app, "POST", "/api/qqbot/bind/rebind", self.api.qqbot_rebind)
        self._route(app, "POST", "/api/qqbot/bind/unbind", self.api.qqbot_unbind)

        self._route(app, "GET", "/favicon.ico", self._favicon)
        self._route(app, "GET", "/image/{name}", self._image)
        self._route(app, "GET", "/assets/{name}", self._asset)
        self._route(app, "*", "/magpie", self._magpie_page)
        self._route(app, "*", "/magpie/{tail:.*}", self._magpie_page)
        self._route(app, "GET", "/api/extensions", self.api.extensions)
        self._route(app, "GET", "/", self._index)
        # 兜底路由承接所有方法：先问 HTTP 扩展（子插件挂载的页面与接口），
        # 都不认领时再回落到面板自己的 SPA。
        self._route(app, "*", "/{tail:.*}", self._catch_all)
        return app

    def _route(self, app: web.Application, method: str, path: str, handler: Any) -> None:
        app.router.add_route(method, path, handler)
        if self.base_path:
            prefixed = f"{self.base_path}{path}" if path != "/" else f"{self.base_path}/"
            app.router.add_route(method, prefixed, handler)

    # ------------------------------------------------------------------
    # 中间件
    # ------------------------------------------------------------------

    @web.middleware
    async def _error_middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except ValueError as exc:
            return _json_error(str(exc), status=400)
        except Exception as exc:
            self.logger.exception(f"面板请求处理失败 path={request.path}: {exc}")
            return _json_error("服务器处理请求失败", status=500)

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        # robots 规则须公开读取；根路径与前缀别名均不依赖会话或扩展鉴权声明。
        if request.method in {"GET", "HEAD"} and request.path in {
            "/robots.txt",
            f"{self.base_path}/robots.txt",
        }:
            return await handler(request)
        path = self._strip_base(request.path)
        ip = self.request_ip(request)
        loopback = is_loopback(ip)
        configured = self.passwords.configured

        # 来源 IP 白名单：**最先**判定，连静态资源与 SPA 外壳都不放给名单外的来源。
        # 回环地址由 IpAllowList.allows() 永久放行（白名单配错时的逃生通道）。
        if path not in _ALLOW_LIST_EXEMPT_PATHS and not self.ip_allow_list.allows(ip):
            self._note_denied(ip, path)
            return _json_error(
                "来源 IP 不在面板白名单（dashboard.allowed_ips）内",
                status=403,
                allowed_ips=False,
            )

        # 扩展的数据接口可能不在 /api/ 下，初始化保护与会话校验必须共用这个判据。
        extension_protected = self._extension_requires_auth(path)
        magpie_protected = is_magpie_page_path(path)
        if path in _PRE_SESSION_STATE_CHANGE_PATHS and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            # 会话建立前无法校验 CSRF token，用 Content-Type / Origin 兜住跨站提交
            guarded = _cross_site_guard(request, trust_proxy=self.config.trust_proxy_headers)
            if guarded is not None:
                return guarded

        if not configured:
            # 未设置密码：禁止外网访问；本机只允许进入设置流程。
            # 状态接口与静态资源始终可访问，便于前端展示明确的提示。
            if path == "/api/auth/status" or (
                not path.startswith(_API_PREFIX)
                and not extension_protected
                and not magpie_protected
            ):
                return await handler(request)
            if not loopback:
                return _json_error(
                    "面板尚未设置登录密码，已禁止外网访问。"
                    "请在本机打开面板设置密码，或由超级管理员在 QQ 私聊发送 /set_password 设置",
                    status=403,
                    setup_required=True,
                    loopback=False,
                )
            if path == "/api/auth/setup":
                return await handler(request)
            return _json_error(
                "面板尚未设置登录密码，请先在本机完成设置",
                status=403,
                setup_required=True,
                loopback=True,
            )

        public = {
            "/healthz",
            "/",
            "/favicon.ico",
            "/api/auth/status",
            "/api/auth/login",
            # 已配置密码时由处理器直接返回「请直接登录」，避免暴露为需登录接口
            "/api/auth/setup",
        }
        # 子插件挂载的接口（auth_prefixes）与面板 /api 一样必须先有会话；
        # 其余静态资源与 SPA 页面本身不需要鉴权（数据全部来自受保护的接口）
        if not extension_protected and not magpie_protected and (
            not path.startswith(_API_PREFIX) or path in public
        ):
            return await handler(request)

        token = request.headers.get("X-Token") or request.cookies.get(COOKIE_NAME) or ""
        session = self.sessions.get(token, password_revision=self.passwords.revision)
        if session is None:
            return _json_error("需要登录", status=401)
        request["dashboard_session"] = session
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not magpie_protected:
            supplied = request.headers.get("X-CSRF-Token", "")
            if not supplied or not secrets_equal(supplied, session.csrf_token):
                return _json_error("CSRF 校验失败，请刷新页面后重试", status=403)
        if extension_protected:
            denied = self._extension_permission_error(request, path)
            if denied is not None:
                return denied
        return await handler(request)

    def _extension_permission_error(self, request: web.Request, path: str) -> web.Response | None:
        try:
            permission = extension_request_permission(self._extension_for(path), method=request.method, path=path)
        except Exception as exc:
            # 声明出错必须拒绝访问，不能按普通操作放行。
            self.logger.warning(f"扩展权限声明无效 path={path}: {type(exc).__name__}")
            return _json_error("扩展接口权限声明无效，已拒绝请求", status=403)
        if permission == "manage":
            return self.api._require_manage(request)
        return None

    async def _security_headers(self, request: web.Request, response: web.StreamResponse) -> None:
        response.headers["X-Robots-Tag"] = "noindex, nofollow, nosnippet, noimageindex"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob: https:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; media-src 'self' blob:; "
            "worker-src 'self' blob:; base-uri 'none'; form-action 'none'"
        )
        path = self._strip_base(request.path)
        if path == "/qqbot" or path.startswith("/qqbot/"):
            # 机器人通道页嵌在面板内容区（同源 iframe）里，保留侧栏；只允许同源嵌套。
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if is_magpie_page_path(path):
            # Magpie API 与页面外壳必须实时；带版本参数的静态资源允许浏览器缓存，
            # 否则远端反复拉取数 MB 的 i18n.js/app.js 会非常慢。
            if path == "/magpie" or path.startswith("/magpie/") and (
                path == "/magpie/" or path.startswith("/magpie/api/")
            ):
                response.headers["Cache-Control"] = "no-store"
            elif request.query.get("v") and response.status in {200, 304}:
                response.headers["Cache-Control"] = "public, max-age=86400, immutable"
            elif "Cache-Control" not in response.headers:
                response.headers["Cache-Control"] = "public, max-age=3600"
        elif path.startswith(_API_PREFIX) or self._extension_requires_auth(path):
            response.headers["Cache-Control"] = "no-store"
        from .api_parts.plugin_views import apply_plugin_view_headers

        apply_plugin_view_headers(request, response)

    def _strip_base(self, path: str) -> str:
        if self.base_path and path.startswith(self.base_path):
            stripped = path[len(self.base_path) :]
            return stripped or "/"
        return path

    # ------------------------------------------------------------------
    # 静态资源
    # ------------------------------------------------------------------

    async def _robots(self, request: web.Request) -> web.StreamResponse:
        return web.Response(
            text="User-agent: *\nDisallow: /\n",
            content_type="text/plain",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def _index(self, request: web.Request) -> web.StreamResponse:
        if not _INDEX_FILE.is_file():
            return web.Response(
                text=(
                    "网页面板前端资源缺失。\n"
                    f"请在 {_STATIC_DIR.parent / 'frontend'} 目录执行 npm install && npm run build 生成 web/ 产物。"
                ),
                content_type="text/plain",
                status=503,
            )
        return web.FileResponse(_INDEX_FILE, headers={"Cache-Control": "no-store"})

    async def _spa_fallback(self, request: web.Request) -> web.StreamResponse:
        path = self._strip_base(request.path)
        if path.startswith(_API_PREFIX):
            return _json_error("接口不存在", status=404)
        return await self._index(request)

    async def _catch_all(self, request: web.Request) -> web.StreamResponse:
        """扩展优先、面板兜底的统一入口。"""
        path = self._strip_base(request.path)
        extension = self._extension_for(path)
        if extension is not None:
            handler = getattr(extension, "handle_request", None)
            if callable(handler):
                response = await handler(request, path)
                if response is not None:
                    return response
        if request.method not in {"GET", "HEAD"}:
            return _json_error("接口不存在", status=404)
        return await self._spa_fallback(request)

    async def _asset(self, request: web.Request) -> web.StreamResponse:
        return self._static_file("assets", request.match_info.get("name", ""))

    async def _image(self, request: web.Request) -> web.StreamResponse:
        return self._static_file("image", request.match_info.get("name", ""))

    async def _favicon(self, request: web.Request) -> web.StreamResponse:
        icon = _STATIC_DIR / "image" / "icon.webp"
        if icon.is_file():
            return web.FileResponse(icon, headers={"Cache-Control": "public, max-age=86400"})
        return web.Response(status=404)

    def _static_file(self, folder: str, name: str) -> web.StreamResponse:
        candidate = (Path(folder) / name).as_posix()
        if ".." in Path(candidate).parts or not candidate:
            return web.Response(status=404)
        target = (_STATIC_DIR / candidate).resolve()
        try:
            target.relative_to(_STATIC_DIR.resolve())
        except ValueError:
            return web.Response(status=404)
        if not target.is_file():
            target = self._replacement_asset(folder, name)
            if target is None:
                return web.Response(status=404)
        return web.FileResponse(target, headers={"Cache-Control": "public, max-age=3600"})

    def _replacement_asset(self, folder: str, name: str) -> Path | None:
        """前端重新构建后，旧标签页仍可能按旧哈希名懒加载 chunk。

        同一入口 chunk 只改变哈希后缀（``Deploy-旧.js`` → ``Deploy-新.js``）；
        若缺失文件可按“前缀 + 扩展名”唯一映射到新产物，就返回它，避免旧页面
        因旧资源被清理而整页报错。无法唯一匹配时仍按 404 处理。
        """
        if folder != "assets":
            return None
        file_name = Path(name).name
        if file_name != name or "." not in file_name:
            return None
        stem, suffix = Path(file_name).stem, Path(file_name).suffix
        if "-" not in stem:
            return None
        prefix = stem.rsplit("-", 1)[0]
        if not prefix:
            return None
        assets_dir = _STATIC_DIR / "assets"
        try:
            matches = [
                item
                for item in assets_dir.iterdir()
                if item.is_file()
                and item.suffix == suffix
                and "-" in item.stem
                and item.stem.rsplit("-", 1)[0] == prefix
            ]
        except OSError:
            return None
        if len(matches) != 1:
            return None
        target = matches[0].resolve()
        try:
            target.relative_to(_STATIC_DIR.resolve())
        except ValueError:
            return None
        return target

    async def _magpie_page(self, request: web.Request) -> web.StreamResponse:
        return await self._magpie_page_proxy.handle(request)

    async def _healthz(self, request: web.Request) -> web.StreamResponse:
        return web.json_response(
            {
                "ok": True,
                "uptime_seconds": self.uptime_seconds,
                "version": self.version,
                "plugin": self.plugin_name,
            }
        )

    # ------------------------------------------------------------------
    # 会话 / 令牌 / 机器人信息
    # ------------------------------------------------------------------

    def verify_password(self, supplied: str) -> bool:
        """校验面板密码（恒定时间比较，由 PanelPasswordStore 负责）。"""
        return self.passwords.verify(supplied)

    def create_session(self, request: web.Request) -> Any:
        """登录成功后创建会话（绑定当前密码版本）。"""
        return self.sessions.create(
            ip=self.request_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
            password_revision=self.passwords.revision,
        )

    def request_ip(self, request: web.Request) -> str:
        return client_ip(request, trust_proxy=self.trust_proxy)

    def set_session_cookie(self, response: web.StreamResponse, token: str) -> None:
        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            secure=self.secure_cookies,
            samesite="Lax",
            path=self.base_path or "/",
            max_age=int(self.sessions.timeout_seconds),
        )

    def clear_session_cookie(self, response: web.StreamResponse) -> None:
        response.del_cookie(COOKIE_NAME, path=self.base_path or "/")

    async def bot_info(self) -> dict[str, Any]:
        """缓存身份信息，但连接／断开后下一次读取必须立即重新探测。"""
        ttl = float(self.runtime_config.bot_info_cache_ttl)
        connected = bool(getattr(self.adapter, "connected", False))
        now = time.time()
        if ttl > 0 and self._bot_cache and self._bot_cache_connected == connected and now - self._bot_cache_at < ttl:
            return self._bot_cache
        async with self._bot_lock:
            connected = bool(getattr(self.adapter, "connected", False))
            if (
                ttl > 0
                and self._bot_cache
                and self._bot_cache_connected == connected
                and time.time() - self._bot_cache_at < ttl
            ):
                return self._bot_cache
            info = await self._probe_bot()
            self._bot_cache = info
            self._bot_cache_at = time.time()
            # 保留探测前的连接状态；探测期间若发生变化，下一次读取仍会失效。
            self._bot_cache_connected = connected
            return info

    async def _probe_bot(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "online": False,
            "user_id": None,
            "nickname": "",
            "app_name": "",
            "app_version": "",
            "avatar_url": "",
        }
        adapter = self.adapter
        if adapter is None:
            return info
        info["online"] = bool(getattr(adapter, "connected", False))
        call_api = getattr(adapter, "call_api", None)
        if not callable(call_api):
            return info
        try:
            payload = await asyncio.wait_for(call_api("get_login_info", {}, 5.0), timeout=8.0)
        except Exception:
            payload = None
        data = _unwrap(payload)
        if data:
            info["online"] = True
            info["user_id"] = data.get("user_id")
            info["nickname"] = str(data.get("nickname") or "")
        try:
            payload = await asyncio.wait_for(call_api("get_version_info", {}, 5.0), timeout=8.0)
        except Exception:
            payload = None
        data = _unwrap(payload)
        if data:
            info["app_name"] = str(data.get("app_name") or "")
            info["app_version"] = str(data.get("app_version") or "")
        # qlogo 只接受真实 QQ 号：官方通道的 ID 可能是 openid 字符串，
        # 拿去请求头像必然 404 且会把 ID 发到第三方。
        if _is_numeric_id(info["user_id"]):
            info["avatar_url"] = f"https://q1.qlogo.cn/g?b=qq&nk={info['user_id']}&s=640"
        return info

    def _warn_invalid_allow_entries(self, allow_list: IpAllowList) -> None:
        """白名单里有解析不了的条目时告警。

        这些条目**不会**被当成放行：它们永远匹配不上，所以最终效果是除本机外全拒。
        这条日志是用户唯一的线索，必须说清「不是没生效，而是把门关得更紧了」。
        """
        if not allow_list.invalid:
            return
        self.logger.warning(
            "面板白名单含无法解析的条目，已忽略（除本机外将全部拒绝访问）: " + ", ".join(allow_list.invalid)
        )

    def _note_denied(self, ip: str, path: str) -> None:
        """记录一次白名单拒绝；同一来源 5 分钟内只记一条，防止公网扫描刷屏。"""
        now = time.monotonic()
        if now - self._denied_logged.get(ip, 0.0) < _DENIED_LOG_INTERVAL:
            return
        if len(self._denied_logged) >= 128:
            self._denied_logged.clear()
        self._denied_logged[ip] = now
        self.logger.warning(f"面板拒绝白名单外的来源: ip={ip} path={path}")

    def apply_runtime_config(self, config: DashboardConfig) -> None:
        """让「运行期安全」的插件配置字段原地生效。

        只刷新不涉及监听端口 / 会话 / 安全开关的部分：
        - log_buffer_size / history_max_days：立刻重建内存缓冲与历史裁剪；
        - allowed_ips：重新编译白名单，下一次请求立即按新名单判定；
        - bot_info_cache_ttl、延迟探针四项：由读取方按 runtime_config 按需取用。

        绑定期字段（host / port / base_path）与安全类字段**不在这里处理** —— 它们仍以
        启动快照 self.config 为准，面板继续提示「需要重启 NeoBot」。
        """
        self.runtime_config = config
        self.metrics.set_log_buffer_capacity(config.log_buffer_size)
        self.metrics.set_history_max_days(config.history_max_days)
        self.ip_allow_list = build_ip_allow_list(config.allowed_ips)
        self._warn_invalid_allow_entries(self.ip_allow_list)

    async def probe_latency(self) -> float | None:
        """测量一次 API 往返延迟并写入指标。"""
        adapter = self.adapter
        call_api = getattr(adapter, "call_api", None) if adapter is not None else None
        if not callable(call_api):
            return None
        started = time.perf_counter()
        ok = False
        try:
            payload = await asyncio.wait_for(call_api("get_status", {}, 5.0), timeout=8.0)
            ok = payload is not None
        except Exception:
            ok = False
        elapsed = (time.perf_counter() - started) * 1000.0
        self.metrics.record_latency(elapsed if ok else None, ok=ok)
        return elapsed if ok else None

    def describe(self) -> dict[str, Any]:
        """面板自身状态（供诊断接口使用）。"""
        return {
            **self.connection_info(),
            "host": self.config.host,
            "base_path": self.base_path,
            "password_configured": self.passwords.configured,
            "manage_plugins": self.manage_plugins,
            "allow_remote_manage": self.allow_remote_manage,
            "loopback_only": is_loopback(self.config.host),
            "allowed_ips": self.ip_allow_list.describe(),
            "sessions": self.sessions.describe(),
            "system": system_module.snapshot(data_dir=self.data_dir),
            "extensions": self.describe_extensions(),
        }

    def connection_info(self) -> dict[str, Any]:
        """只读运行快照；未监听时不返回配置推测出的可用端口或地址。"""
        available = self._site is not None and self.public_url is not None
        return {
            "available": available,
            "url": self.public_url if available else None,
            "local_url": self.public_url if available else None,
            "port": self.bound_port if available else None,
            "listen_host": self.config.host,
            "base_path": self.base_path,
        }


def _is_numeric_id(value: Any) -> bool:
    """纯数字才是真实 QQ 号（官方 openid 是字符串，不能拿去请求 qlogo）。"""
    text = str(value or "").strip()
    return text.isdigit() and text != "0"


def _unwrap(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload
