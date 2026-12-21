"""Pinned upstream CLI binaries. Mirrors only transport bytes, never metadata."""

from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from neobot_app.utils.http import shared_ssl_context

VERSION = "0.1.6363"
DOWNLOAD_PARALLELISM = 4
_MIN_PART_BYTES = 1024 * 1024

#: 上游最新发布元数据（GitHub Release API）和发布包地址前缀。
RELEASES_LATEST_API = "https://api.github.com/repos/yetone/magpie-releases/releases/latest"
_RELEASE_BASE = "https://github.com/yetone/magpie-releases/releases/download"
_VERSION_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class _RangeUnsupported(ValueError):
    """下载源不支持 Range 分段，让调用方回退单流下载。"""


@dataclass(frozen=True)
class Release:
    """一个可下载的 Magpie 版本：版本号 + 当前平台资产的大小与 SHA-256。"""

    version: str
    size: int
    sha256: str

    @property
    def asset(self) -> tuple[int, str]:
        return (self.size, self.sha256)


def pinned_release(key: str | None = None) -> Release | None:
    """内置锁定的发布条目；当前平台没有资产时返回 None。"""
    asset_key = key or platform_key()
    asset = _ASSETS.get(asset_key)
    if asset is None:
        return None
    return Release(VERSION, int(asset[0]), str(asset[1]))


def _validate_version(version: str) -> str:
    text = str(version or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not _VERSION_PATTERN.match(text):
        raise ValueError("Magpie 版本号格式无效")
    return text


def version_key(version: str) -> tuple[int, ...]:
    """比较用的版本键：按数字段比较（0.1.10 > 0.1.9），非数字后缀忽略。"""
    text = str(version or "").strip().lstrip("vV")
    parts: list[int] = []
    for segment in text.split("."):
        digits = "".join(ch for ch in segment if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    """``latest`` 是否比 ``current`` 新；无法解析时视为不更新。"""
    if not str(latest or "").strip():
        return False
    if not str(current or "").strip():
        return True
    latest_key, current_key = version_key(latest), version_key(current)
    if not latest_key:
        return False
    if not current_key:
        return True
    length = max(len(latest_key), len(current_key))
    return latest_key + (0,) * (length - len(latest_key)) > current_key + (0,) * (length - len(current_key))


def parse_release(payload: Any, *, key: str | None = None) -> Release:
    """解析 GitHub Release API 响应里当前平台资产的版本/大小/SHA-256。"""
    if not isinstance(payload, dict):
        raise RuntimeError("Magpie 发布信息格式异常，暂时无法升级")
    version = _validate_version(str(payload.get("tag_name") or ""))
    asset_name = f"magpie-cli-{key or platform_key()}"
    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise RuntimeError("Magpie 发布信息缺少资产列表，暂时无法升级")
    asset: dict[str, Any] | None = None
    for item in assets:
        if isinstance(item, dict) and str(item.get("name") or "") == asset_name:
            asset = item
            break
    if asset is None:
        raise RuntimeError("最新 Magpie 版本暂不支持当前平台")
    try:
        size = int(asset.get("size"))
    except (TypeError, ValueError):
        size = 0
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        digest = digest.split(":", 1)[1].strip()
    if size <= 0 or not _SHA256_PATTERN.match(digest):
        raise RuntimeError("Magpie 发布信息缺少校验值，暂时无法升级")
    return Release(version, size, digest.lower())


async def fetch_latest_release() -> Release:
    """查询上游最新 Magpie 版本（用于控制台内检查更新/升级）。"""
    key = platform_key()
    if key not in _ASSETS:
        raise ValueError("仅支持 Windows、macOS、Linux 的 x64 和 ARM64 版本")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15, connect=5),
            follow_redirects=True,
            max_redirects=4,
            verify=shared_ssl_context(trust_env=True),
            headers={
                "User-Agent": "NeoBot-Magpie-Installer/1.0",
                "Accept": "application/vnd.github+json",
            },
        ) as client:
            response = await client.get(RELEASES_LATEST_API)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("获取 Magpie 最新版本失败，请检查网络或代理后重试") from None
    return parse_release(payload, key=key)


_ASSETS = {
    "linux-amd64": (105025698, "c82522efcd904a65243eb0b09f07b4a8136d96376cb1bde3edcf28627bf7cadc"),
    "linux-arm64": (96534690, "cf4863c180423e550bfe8fa1497defef29eb4aefdbc8c32b199625ed574bfe91"),
    "darwin-amd64": (106425488, "c831742f9bc966d6e69836b5b8ce2c66c34e64b68e18ce8a5523a76c898f7c8f"),
    "darwin-arm64": (98592002, "4fb4b1e99c1e0fe59f76f2de9f0e38e5b7550ed28aa08185577d0a96a85cdc95"),
    "windows-amd64.exe": (107557376, "1079a3606e690a481819f0dad691dbac7d3f4e04a47d50220596ff176cf91bb4"),
    "windows-arm64.exe": (98174976, "c732daf1d56721b62d663d86c9b8def9794a7ab5bfb777b1d535d1bc80323671"),
}
MIRRORS = {
    "ghproxy": ("gh-proxy.com", "https://gh-proxy.com/"),
    "ghfast": ("ghfast.top", "https://ghfast.top/"),
    "edgeone": ("edgeone.gh-proxy.org", "https://edgeone.gh-proxy.org/"),
    "gh-proxy-org": ("gh-proxy.org", "https://gh-proxy.org/"),
    "hk-gh-proxy": ("hk.gh-proxy.org", "https://hk.gh-proxy.org/"),
    "gh-monlor": ("gh.monlor.com", "https://gh.monlor.com/"),
    "gh-catmak": ("gh.catmak.name", "https://gh.catmak.name/"),
    "gh-keleyaa": ("ghp.keleyaa.com", "https://ghp.keleyaa.com/"),
    "cdn-gh-proxy": ("cdn.gh-proxy.org", "https://cdn.gh-proxy.org/"),
    "official": ("GitHub 官方", ""),
}


def platform_key() -> str:
    system = platform.system().lower()
    cpu = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(cpu, cpu)
    return f"{system}-{arch}" + (".exe" if system == "windows" else "")


def verified(path: Path, *, release: Release | None = None) -> bool:
    if release is None:
        pinned = pinned_release()
        asset = pinned.asset if pinned is not None else None
    else:
        asset = release.asset
    if not asset or path.is_symlink() or not path.is_file() or path.stat().st_size != asset[0]:
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == asset[1]


def _progress(
    *,
    phase: str,
    source: str,
    attempt: int,
    attempts: int,
    downloaded: int,
    total: int,
    speed_bps: float = 0.0,
) -> dict[str, Any]:
    return {
        "phase": phase,
        "mirror": source,
        "mirror_label": MIRRORS[source][0],
        "attempt": attempt,
        "attempts": attempts,
        "downloaded": max(0, int(downloaded)),
        "total": max(0, int(total)),
        "percent": round(min(100.0, downloaded * 100.0 / total), 1) if total > 0 else 0.0,
        "speed_bps": max(0.0, float(speed_bps)),
    }


def _emit(on_progress: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
    if on_progress is not None:
        on_progress(payload)


async def _transfer(
    client: httpx.AsyncClient,
    url: str,
    target: Path,
    asset: tuple[int, str],
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    source: str = "",
    attempt: int = 1,
    attempts: int = 1,
) -> None:
    size, expected = asset
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        if response.url.scheme != "https":
            raise ValueError("下载源不安全")
        digest = hashlib.sha256()
        received = 0
        last_emit = time.monotonic()
        last_sample_at = last_emit
        last_sample_bytes = 0
        speed = 0.0
        _emit(
            on_progress,
            _progress(
                phase="downloading", source=source, attempt=attempt, attempts=attempts,
                downloaded=0, total=size,
            ),
        )
        with target.open("wb") as file:
            async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                received += len(chunk)
                if received > size:
                    raise ValueError("文件过大")
                digest.update(chunk)
                file.write(chunk)
                now = time.monotonic()
                if received >= size or now - last_emit >= 0.2:
                    elapsed = now - last_sample_at
                    if elapsed > 0:
                        current = (received - last_sample_bytes) / elapsed
                        speed = current if speed <= 0 else speed * 0.7 + current * 0.3
                        last_sample_at = now
                        last_sample_bytes = received
                    _emit(
                        on_progress,
                        _progress(
                            phase="downloading", source=source, attempt=attempt, attempts=attempts,
                            downloaded=received, total=size, speed_bps=speed,
                        ),
                    )
                    last_emit = now
        if received != size:
            raise ValueError("校验失败")
        _emit(
            on_progress,
            _progress(
                phase="verifying", source=source, attempt=attempt, attempts=attempts,
                downloaded=received, total=size,
            ),
        )
        if digest.hexdigest() != expected:
            raise ValueError("校验失败")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


async def _download_parts(
    client: httpx.AsyncClient,
    url: str,
    target: Path,
    asset: tuple[int, str],
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    source: str = "",
    attempt: int = 1,
    attempts: int = 1,
) -> None:
    """Range 多连接并行下载同一个临时文件；服务端不支持 Range 时抛 _RangeUnsupported。"""
    size, expected = asset
    workers = max(1, min(DOWNLOAD_PARALLELISM, size // _MIN_PART_BYTES))
    if workers <= 1:
        await _transfer(
            client, url, target, asset,
            on_progress=on_progress, source=source, attempt=attempt, attempts=attempts,
        )
        return
    with target.open("wb") as file:
        file.truncate(size)
    part_size = (size + workers - 1) // workers
    ranges = [
        (start, min(size, start + part_size) - 1)
        for start in range(0, size, part_size)
    ]
    received_total = 0
    last_emit = time.monotonic()
    last_sample_at = last_emit
    last_sample_bytes = 0
    speed = 0.0

    def report(force: bool = False) -> None:
        nonlocal last_emit, last_sample_at, last_sample_bytes, speed
        now = time.monotonic()
        if not force and now - last_emit < 0.2:
            return
        elapsed = now - last_sample_at
        if elapsed > 0:
            current = (received_total - last_sample_bytes) / elapsed
            speed = current if speed <= 0 else speed * 0.7 + current * 0.3
            last_sample_at = now
            last_sample_bytes = received_total
        _emit(
            on_progress,
            _progress(
                phase="downloading", source=source, attempt=attempt, attempts=attempts,
                downloaded=received_total, total=size, speed_bps=speed,
            ),
        )
        last_emit = now

    _emit(
        on_progress,
        _progress(
            phase="downloading", source=source, attempt=attempt, attempts=attempts,
            downloaded=0, total=size,
        ),
    )

    async def fetch(start: int, end: int) -> None:
        nonlocal received_total
        expected_len = end - start + 1
        got = 0
        async with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as response:
            response.raise_for_status()
            if response.url.scheme != "https":
                raise ValueError("下载源不安全")
            if response.status_code != 206:
                raise _RangeUnsupported("下载源不支持分段下载")
            with target.open("r+b", buffering=0) as file:
                file.seek(start)
                async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                    got += len(chunk)
                    if got > expected_len:
                        raise ValueError("文件过大")
                    file.write(chunk)
                    received_total += len(chunk)
                    report()
        if got != expected_len:
            raise ValueError("校验失败")
        report()

    tasks = [asyncio.create_task(fetch(start, end)) for start, end in ranges]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        if pending:
            await asyncio.gather(*pending)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    report(force=True)
    if received_total != size:
        raise ValueError("校验失败")
    _emit(
        on_progress,
        _progress(
            phase="verifying", source=source, attempt=attempt, attempts=attempts,
            downloaded=received_total, total=size,
        ),
    )
    digest = await asyncio.to_thread(_sha256_file, target)
    if digest != expected:
        raise ValueError("校验失败")


async def download(
    target: Path,
    mirror: str,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    *,
    release: Release | None = None,
) -> None:
    key = platform_key()
    if key not in _ASSETS:
        raise ValueError("仅支持 Windows、macOS、Linux 的 x64 和 ARM64 版本")
    if mirror != "auto" and mirror not in MIRRORS:
        raise ValueError("下载源不存在")
    if release is None:
        pinned = pinned_release(key)
        if pinned is None:
            raise ValueError("仅支持 Windows、macOS、Linux 的 x64 和 ARM64 版本")
        release = pinned
    version = _validate_version(release.version)
    asset = release.asset
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix="magpie-", suffix=".part")
    os.close(fd)
    part = Path(temp)
    sources = list(MIRRORS) if mirror == "auto" else [mirror]
    release_base = f"{_RELEASE_BASE}/v{version}"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=8), follow_redirects=True, max_redirects=6,
            verify=shared_ssl_context(trust_env=True),
            headers={
                "Accept-Encoding": "identity",
                # ghfast 会拒绝 Python httpx 默认 UA（403）；用稳定 UA 兼容代理镜像。
                "User-Agent": "NeoBot-Magpie-Installer/1.0",
            },
        ) as client:
            for attempt, source in enumerate(sources, start=1):
                url = f"{MIRRORS[source][1]}{release_base}/magpie-cli-{key}"
                _emit(
                    on_progress,
                    _progress(
                        phase="connecting", source=source, attempt=attempt, attempts=len(sources),
                        downloaded=0, total=asset[0],
                    ),
                )
                try:
                    async with asyncio.timeout(900):
                        if asset[0] >= _MIN_PART_BYTES * 2:
                            try:
                                await _download_parts(
                                    client, url, part, asset,
                                    on_progress=on_progress, source=source,
                                    attempt=attempt, attempts=len(sources),
                                )
                            except _RangeUnsupported:
                                await _transfer(
                                    client, url, part, asset,
                                    on_progress=on_progress, source=source,
                                    attempt=attempt, attempts=len(sources),
                                )
                        else:
                            await _transfer(
                                client, url, part, asset,
                                on_progress=on_progress, source=source,
                                attempt=attempt, attempts=len(sources),
                            )
                except (httpx.HTTPError, ValueError, TimeoutError):
                    continue
                part.chmod(0o700)
                os.replace(part, target)
                return
        raise RuntimeError("下载或 SHA-256 校验失败，请检查网络或更换镜像")
    finally:
        part.unlink(missing_ok=True)
