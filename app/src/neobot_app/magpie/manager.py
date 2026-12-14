"""Only manage the verified, private copy of Magpie started by this dashboard."""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx

from . import releases
from .credentials import MAGPIE_BASE_URL


class MagpieManager:
    gateway_url = MAGPIE_BASE_URL

    def __init__(self, data_dir: Path, web_port: int = 9982) -> None:
        self.root = (data_dir / "magpie").resolve()
        self.binary = self.root / ("magpie.exe" if os.name == "nt" else "magpie")
        self.web_port = web_port
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._web_key = ""
        self._ready = False
        self._error = ""
        self._enabled = self.root / "autostart"

    @property
    def running(self) -> bool:
        return self._ready and self._proc is not None and self._proc.returncode is None

    @property
    def gateway_key(self) -> str:
        # Magpie 的回环接口用 magpie-<app> 标记调用方；它不是访问密钥。
        return "magpie-neobot" if self.running else ""

    def web_url(self) -> str:
        if not self.running:
            raise RuntimeError("Magpie 未运行")
        return f"http://127.0.0.1:{self.web_port}/?k={self._web_key}"

    async def status(self) -> dict[str, Any]:
        installed = self.binary.is_file() and not self.binary.is_symlink()
        error = self._error
        if self._ready and not self.running:
            error = "Magpie 已意外退出，请重新启动"
        return {
            "running": self.running,
            "installed": installed,
            "version": releases.VERSION if installed else "",
            "web_port": self.web_port,
            "mirrors": [{"id": k, "label": v[0]} for k, v in releases.MIRRORS.items()],
            "busy": self._lock.locked(),
            "error": error,
        }

    async def install(self, mirror: str = "auto") -> dict[str, Any]:
        async with self._lock:
            if self.running:
                raise RuntimeError("请先停止 Magpie")
            self._error = ""
            try:
                await releases.download(self.binary, mirror)
            except (ValueError, RuntimeError) as exc:
                self._error = str(exc)
            except OSError:
                self._error = "安装失败，请检查目录权限与磁盘空间"
        return await self.status()

    def _environment(self) -> dict[str, str]:
        # Never hand bot/provider credentials or host Magpie settings to the child.
        keep = {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "LANG", "LC_ALL", "TZ",
                "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
        env = {key: value for key, value in os.environ.items() if key.upper() in keep}
        for key, name in {
            "HOME": "home", "USERPROFILE": "home", "APPDATA": "config", "LOCALAPPDATA": "local",
            "XDG_CONFIG_HOME": "config", "XDG_STATE_HOME": "state", "XDG_DATA_HOME": "data",
            "XDG_CACHE_HOME": "cache", "TMP": "temp", "TEMP": "temp", "TMPDIR": "temp",
        }.items():
            path = self.root / name
            path.mkdir(mode=0o700, exist_ok=True)
            env[key] = str(path)
        env["MAGPIE_ADDR"] = "127.0.0.1:9983"
        env["MAGPIE_WEB_KEY"] = self._web_key
        return env

    async def _wait_ready(self) -> None:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
            async with asyncio.timeout(30):
                while self._proc is not None and self._proc.returncode is None:
                    try:
                        ping = await client.get(self.gateway_url.removesuffix("/v1") + "/api/hello")
                        if ping.status_code == 200 and ping.json().get("name") == "magpie":
                            page = await client.get(f"http://127.0.0.1:{self.web_port}/")
                            if page.status_code in (200, 401, 403):
                                return
                    except (httpx.HTTPError, ValueError, AttributeError):
                        pass
                    await asyncio.sleep(0.25)
                raise RuntimeError("启动时进程退出")

    async def restore(self) -> None:
        if self._enabled.is_file():
            await self.start()

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self.running:
                return await self.status()
            self._error = ""
            if not await asyncio.to_thread(releases.verified, self.binary):
                self._error = "本地 Magpie 校验未通过，请重新安装"
            elif self.web_port == 9983:
                self._error = "独立页面不能使用网关端口 9983"
            else:
                try:
                    for port in (self.web_port, 9983):
                        with socket.socket() as probe:
                            probe.bind(("127.0.0.1", port))
                except OSError:
                    self._error = f"端口 {port} 已占用或不可用，未接管其他进程"
                else:
                    self._ready = False
                    self._web_key = secrets.token_hex(32)
                    try:
                        self._proc = await asyncio.create_subprocess_exec(
                            str(self.binary), "web", "--addr", f"127.0.0.1:{self.web_port}", "--no-open",
                            cwd=self.root, env=self._environment(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        )
                        await self._wait_ready()
                        self._enabled.touch(mode=0o600)
                        self._ready = True
                    except asyncio.CancelledError:
                        await self._terminate()
                        raise
                    except (OSError, RuntimeError):
                        await self._terminate()
                        self._error = "Magpie 启动失败，请检查版本、文件权限与端口"
        return await self.status()

    async def _terminate(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        self._web_key = ""
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)
            except ProcessLookupError:
                return
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._enabled.unlink(missing_ok=True)
            await self._terminate()
            self._error = ""
        return await self.status()

    async def close(self) -> None:
        async with self._lock:
            await self._terminate()
