"""管理员的 Magpie 控制面；不向状态接口返回本地网关凭据。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web

from neobot_app.magpie import releases

from ._common import _json_error, _json_ok


class MagpieControl:
    """每个 DashboardServer 独立管理下载任务和子进程。"""

    def __init__(self, data_dir: Path, web_port: int) -> None:
        from neobot_app.magpie.manager import MagpieManager

        self.manager = MagpieManager(data_dir, web_port=web_port)
        self.web_port = web_port
        self._download: asyncio.Task[None] | None = None
        self._error = ""
        self._operation = asyncio.Lock()

    @property
    def downloading(self) -> bool:
        return self._download is not None and not self._download.done()

    async def status(self) -> dict[str, Any]:
        state = await self.manager.status()
        return {
            "installed": state["installed"], "running": state["running"],
            "version": state["version"], "web_port": self.web_port,
            "busy": self.downloading or state["busy"],
            "download": state.get("download"),
            "error": self._error or state.get("error", ""),
            "mirrors": [{"id": m["id"], "label": m["label"]} for m in state["mirrors"]],
        }

    async def check_update(self) -> dict[str, Any]:
        """检查上游最新版本（只读查询，不改变本地文件）。"""
        return await self.manager.check_update()

    async def _install(self, mirror: str, *, release: Any = None) -> None:
        try:
            if release is None:
                await self.manager.install(mirror)
            else:
                await self.manager.install(mirror, release=release)
        except asyncio.CancelledError:
            self._error = ""
            raise
        except Exception:
            self._error = "下载或校验失败，请更换镜像后重试"

    async def cancel(self) -> dict[str, Any]:
        task = self._download
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._download = None
        self._error = ""
        return await self.status()

    async def change(self, operation: str, mirror: str) -> web.Response:
        if operation == "cancel":
            return _json_ok(await self.cancel())
        if self._operation.locked() or self.downloading:
            return _json_error("Magpie 正在操作中，请稍后重试", status=409)
        async with self._operation:
            self._error = ""
            state = await self.status()
            if state["busy"]:
                return _json_error("Magpie 正忙，请稍后重试", status=409)
            if operation == "install":
                if mirror != "auto" and not any(m["id"] == mirror for m in state["mirrors"]):
                    return _json_error("请从内置镜像列表中选择下载源")
                if state["running"]:
                    return _json_error("请先停止 Magpie 再安装", status=409)
                self._download = asyncio.create_task(self._install(mirror), name="magpie-install")
                return _json_ok({**state, "busy": True, "error": ""})
            if operation == "upgrade":
                if mirror != "auto" and not any(m["id"] == mirror for m in state["mirrors"]):
                    return _json_error("请从内置镜像列表中选择下载源")
                if not state["installed"]:
                    return _json_error("请先安装 Magpie", status=409)
                if state["running"]:
                    return _json_error("请先停止 Magpie 再升级", status=409)
                try:
                    release = await self.manager.latest_release()
                except (ValueError, RuntimeError) as exc:
                    return _json_error(str(exc) or "检查 Magpie 更新失败", status=502)
                except Exception:
                    return _json_error("检查 Magpie 更新失败，请检查网络后重试", status=502)
                if not releases.is_newer(release.version, str(state.get("version") or "")):
                    return _json_error("Magpie 已是最新版本", status=409)
                self._download = asyncio.create_task(
                    self._install(mirror, release=release), name="magpie-upgrade"
                )
                return _json_ok({**state, "busy": True, "error": ""})
            if operation == "start":
                if not state["installed"]:
                    return _json_error("请先安装 Magpie", status=409)
                await self.manager.start()
            elif operation == "stop":
                await self.manager.stop()
            return _json_ok(await self.status())

    async def close(self) -> None:
        if self._download is not None:
            self._download.cancel()
            await asyncio.gather(self._download, return_exceptions=True)
        await self.manager.close()


class MagpieMixin:
    async def magpie_action(self, request: web.Request) -> web.Response:
        denied = self._require_manage(request, action="管理 Magpie")
        if denied is not None:
            return denied
        control = self.console.magpie
        operation = request.path.rsplit("/", 1)[-1]
        try:
            if operation == "status":
                return _json_ok(await control.status())
            if operation == "check-update":
                try:
                    return _json_ok(await control.check_update())
                except (ValueError, RuntimeError) as exc:
                    return _json_error(str(exc) or "检查 Magpie 更新失败", status=502)
                except Exception:
                    self.logger.warning("检查 Magpie 更新失败", reason="unexpected")
                    return _json_error("检查 Magpie 更新失败，请检查网络后重试", status=502)
            if operation in ("catalog", "open"):
                if not (await control.status())["running"]:
                    return _json_error("Magpie 尚未启动", status=409)
                if operation == "catalog":
                    from neobot_app.magpie.catalog import fetch_catalog

                    return _json_ok(await fetch_catalog(control.manager))
                url = control.manager.web_url()
                parsed = urlsplit(url)
                if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
                        or parsed.port != control.web_port or parsed.username is not None):
                    return _json_error("Magpie 管理入口不可用", status=503)
                prefix = str(getattr(self.console, "base_path", "") or "")
                return _json_ok(url=f"{prefix}/magpie/")
            if operation == "cancel":
                return _json_ok(await control.cancel())
            payload = await self._read_json(request)
            mirror = payload.get("mirror", "auto")
            if not isinstance(mirror, str):
                return _json_error("下载源参数无效")
            response = await control.change(operation, mirror)
            if operation in ("start", "stop") and response.status == 200:
                state = await control.status()
                if not state["error"]:
                    # 重建已保存的网关模型，避免启动顺序导致配置需要手动重载。
                    await self._reload_config(extra_changed_paths=("env",))
            return response
        except Exception as exc:
            self.logger.warning("Magpie 管理失败", operation=operation, reason=type(exc).__name__)
            return _json_error("Magpie 操作失败，请检查进程状态与端口占用", status=502)
