"""Pinned upstream CLI binaries. Mirrors only transport bytes, never metadata."""

from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from neobot_app.utils.http import shared_ssl_context

VERSION = "0.1.6363"
DOWNLOAD_PARALLELISM = 4
_MIN_PART_BYTES = 1024 * 1024


class _RangeUnsupported(ValueError):
    """下载源不支持 Range 分段，让调用方回退单流下载。"""


_RELEASE = f"https://github.com/yetone/magpie-releases/releases/download/v{VERSION}"
# https://api.github.com/repos/yetone/magpie-releases/releases/tags/v0.1.6363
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


def verified(path: Path) -> bool:
    asset = _ASSETS.get(platform_key())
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
) -> None:
    key = platform_key()
    if key not in _ASSETS:
        raise ValueError("仅支持 Windows、macOS、Linux 的 x64 和 ARM64 版本")
    if mirror != "auto" and mirror not in MIRRORS:
        raise ValueError("下载源不存在")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix="magpie-", suffix=".part")
    os.close(fd)
    part = Path(temp)
    sources = list(MIRRORS) if mirror == "auto" else [mirror]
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
                url = f"{MIRRORS[source][1]}{_RELEASE}/magpie-cli-{key}"
                _emit(
                    on_progress,
                    _progress(
                        phase="connecting", source=source, attempt=attempt, attempts=len(sources),
                        downloaded=0, total=_ASSETS[key][0],
                    ),
                )
                try:
                    async with asyncio.timeout(900):
                        if _ASSETS[key][0] >= _MIN_PART_BYTES * 2:
                            try:
                                await _download_parts(
                                    client, url, part, _ASSETS[key],
                                    on_progress=on_progress, source=source,
                                    attempt=attempt, attempts=len(sources),
                                )
                            except _RangeUnsupported:
                                await _transfer(
                                    client, url, part, _ASSETS[key],
                                    on_progress=on_progress, source=source,
                                    attempt=attempt, attempts=len(sources),
                                )
                        else:
                            await _transfer(
                                client, url, part, _ASSETS[key],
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
