"""Only manage the verified, private copy of Magpie started by this dashboard."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx

from . import releases
from .credentials import MAGPIE_BASE_URL
from .winjob import KillOnCloseJob
from neobot_app.utils.http import httpx_verify_for_url

#: 网关的调用方钥匙文件名（magpie ``internal/access``：``<配置目录>/caller-keys.json``）
CALLER_KEYS_FILE = "caller-keys.json"


def _debug(message: str, **fields: Any) -> None:
    """DEBUG 留痕（日志模块不可用时静默降级，读钥匙不得因此失败）。"""
    try:
        from neobot_app.utils.logger import get_module_logger

        get_module_logger("magpie").debug(message, **fields)
    except Exception:  # noqa: BLE001
        pass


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
        self._download_progress: dict[str, Any] | None = None
        self._job: KillOnCloseJob | None = None
        self._enabled = self.root / "autostart"
        self._installed_meta = self.root / "installed.json"

    @property
    def running(self) -> bool:
        return self._ready and self._proc is not None and self._proc.returncode is None

    @property
    def gateway_key(self) -> str:
        # Magpie 的回环接口用 magpie-<app> 标记调用方；它不是访问密钥。
        return "magpie-neobot" if self.running else ""

    def caller_keys_paths(self) -> list[Path]:
        """``caller-keys.json`` 的候选位置（子进程被隔离了 HOME/XDG，见 ``_environment``）。

        magpie 的配置目录是 ``$XDG_CONFIG_HOME/magpie``（未设时 ``~/.config/magpie``），
        便携模式则是可执行文件旁的 ``data/``。子进程拿到的是本类的隔离环境变量，所以
        真实位置是 ``<root>/config/magpie/``；另外两个候选只为容忍环境变量没生效的情况。
        """
        return [
            self.root / "config" / "magpie" / CALLER_KEYS_FILE,
            self.root / "home" / ".config" / "magpie" / CALLER_KEYS_FILE,
            self.root / "data" / CALLER_KEYS_FILE,
        ]

    def caller_keys(self) -> list[dict[str, Any]]:
        """读取 ``caller-keys.json``（顶层是数组，每项有 id / name / off / secret）。

        读不到、解析不了一律当「没有钥匙」返回空表，绝不抛错也绝不写文件。
        """
        for path in self.caller_keys_paths():
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError:
                continue
            try:
                payload = json.loads(raw)
            except ValueError as exc:
                _debug(
                    "Magpie caller-keys.json 解析失败，视作没有 caller key",
                    path=str(path),
                    error=f"{type(exc).__name__}: {exc}",
                )
                return []
            if not isinstance(payload, list):
                _debug("Magpie caller-keys.json 不是数组，视作没有 caller key", path=str(path))
                return []
            return [item for item in payload if isinstance(item, dict)]
        return []

    def caller_key(self, name: str) -> str:
        """按名字取一把 enabled 的 caller key 密钥；取不到返回空串。

        只读：找不到同名钥匙不会替用户签发（读配置不得产生副作用），调用方应回退
        默认网关 Key。
        """
        wanted = str(name or "").strip()
        if not wanted:
            return ""
        keys = self.caller_keys()
        if not keys:
            _debug("Magpie 没有可用的 caller-keys.json", caller=wanted)
            return ""
        matched = False
        for item in keys:
            item_name = str(item.get("name") or "").strip()
            if item_name.casefold() != wanted.casefold():
                continue
            matched = True
            if bool(item.get("off")):
                continue
            secret = str(item.get("secret") or "").strip()
            if secret:
                return secret
        _debug(
            "Magpie caller key 停用或没有密钥，回退默认网关 Key",
            caller=wanted,
            matched=matched,
        )
        return ""

    def web_url(self) -> str:
        if not self.running:
            raise RuntimeError("Magpie 未运行")
        return f"http://127.0.0.1:{self.web_port}/?k={self._web_key}"

    def web_auth_cookie(self) -> tuple[str, str]:
        """返回面板同源代理访问 Magpie web 时需要注入的 Cookie。"""
        if not self.running or not self._web_key:
            raise RuntimeError("Magpie 未运行")
        return f"magpie_web_{self.web_port}", self._web_key

    def _load_installed_release(self) -> releases.Release | None:
        """读取上次成功安装/升级写下的版本与校验信息；没有或损坏返回 None。"""
        try:
            payload = json.loads(self._installed_meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            version = releases._validate_version(str(payload.get("version") or ""))
            size = int(payload.get("size"))
            digest = str(payload.get("sha256") or "").strip().lower()
        except (TypeError, ValueError):
            return None
        if size <= 0 or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            return None
        return releases.Release(version, size, digest)

    def _save_installed_release(self, release: releases.Release) -> None:
        """原子更新安装记录（失败不影响已经成功替换的二进制）。"""
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = self._installed_meta.with_suffix(".json.tmp")
            temp.write_text(
                json.dumps(
                    {
                        "version": release.version,
                        "size": release.size,
                        "sha256": release.sha256,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(temp, self._installed_meta)
        except OSError:
            pass

    def installed_version(self) -> str:
        installed = self.binary.is_file() and not self.binary.is_symlink()
        if not installed:
            return ""
        release = self._load_installed_release()
        return release.version if release is not None else releases.VERSION

    async def status(self) -> dict[str, Any]:
        installed = self.binary.is_file() and not self.binary.is_symlink()
        error = self._error
        if self._ready and not self.running:
            error = "Magpie 已意外退出，请重新启动"
        return {
            "running": self.running,
            "installed": installed,
            "version": self.installed_version() if installed else "",
            "web_port": self.web_port,
            "mirrors": [{"id": k, "label": v[0]} for k, v in releases.MIRRORS.items()],
            "busy": self._lock.locked(),
            "download": dict(self._download_progress) if self._download_progress else None,
            "error": error,
        }

    async def check_update(self) -> dict[str, Any]:
        """查询上游最新版本并与本地已安装版本比较（不启动下载）。"""
        current = self.installed_version()
        latest = await releases.fetch_latest_release()
        return {
            "current": current,
            "latest": latest.version,
            "update_available": releases.is_newer(latest.version, current),
        }

    async def latest_release(self) -> releases.Release:
        """取上游最新发布信息（检查更新/升级共用同一上游查询）。"""
        return await releases.fetch_latest_release()

    def _set_download_progress(self, progress: dict[str, Any]) -> None:
        self._download_progress = dict(progress)

    async def install(
        self,
        mirror: str = "auto",
        *,
        release: releases.Release | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if self.running:
                raise RuntimeError("请先停止 Magpie")
            self._error = ""
            self._download_progress = None
            target_release = release
            try:
                if release is None:
                    await releases.download(
                        self.binary, mirror, on_progress=self._set_download_progress
                    )
                    target_release = releases.pinned_release()
                else:
                    await releases.download(
                        self.binary,
                        mirror,
                        on_progress=self._set_download_progress,
                        release=release,
                    )
                if target_release is not None:
                    self._save_installed_release(target_release)
            except (ValueError, RuntimeError) as exc:
                self._error = str(exc)
            except OSError:
                self._error = "安装失败，请检查目录权限与磁盘空间"
            finally:
                self._download_progress = None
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
        # Magpie 是 Go 程序：更积极的 GC 与软堆上限降低常驻内存，
        # 不改变任何功能；GOMEMLIMIT 是软上限，活堆超过时仍可继续工作。
        env["GOGC"] = "50"
        env["GOMEMLIMIT"] = "64MiB"
        return env

    async def _wait_ready(self) -> None:
        async with httpx.AsyncClient(
            timeout=1,
            trust_env=False,
            verify=httpx_verify_for_url(self.gateway_url, trust_env=False),
        ) as client:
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
            installed_release = self._load_installed_release()
            if installed_release is None:
                verified = await asyncio.to_thread(releases.verified, self.binary)
            else:
                verified = await asyncio.to_thread(
                    releases.verified, self.binary, release=installed_release
                )
            if not verified:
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
                    if self._job is not None:
                        self._job.close()
                        self._job = None
                    try:
                        self._proc = await asyncio.create_subprocess_exec(
                            str(self.binary), "web", "--addr", f"127.0.0.1:{self.web_port}", "--no-open",
                            cwd=self.root, env=self._environment(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                        )
                        self._attach_kill_job()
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

    def _attach_kill_job(self) -> None:
        """Windows: 把子进程放进 KILL_ON_JOB_CLOSE Job，父进程退出时一并回收。"""
        if self._proc is None or self._job is not None:
            return
        job = KillOnCloseJob()
        if not job.create():
            return
        if not job.assign(getattr(self._proc, "pid", 0)):
            job.close()
            return
        self._job = job

    async def _terminate(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        self._web_key = ""
        try:
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), 5)
                except ProcessLookupError:
                    pass
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        finally:
            if self._job is not None:
                self._job.close()
                self._job = None

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._enabled.unlink(missing_ok=True)
            await self._terminate()
            self._error = ""
        return await self.status()

    async def close(self) -> None:
        async with self._lock:
            await self._terminate()
