"""Pinned upstream CLI binaries. Mirrors only transport bytes, never metadata."""

from __future__ import annotations

import asyncio
import hashlib
import os
import platform
import tempfile
from pathlib import Path

import httpx

VERSION = "0.1.6363"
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
    "official": ("GitHub 官方", ""),
    "ghfast": ("ghfast.top", "https://ghfast.top/"),
    "ghproxy": ("gh-proxy.com", "https://gh-proxy.com/"),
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


async def _transfer(client: httpx.AsyncClient, url: str, target: Path, asset: tuple[int, str]) -> None:
    size, expected = asset
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        if response.url.scheme != "https":
            raise ValueError("下载源不安全")
        digest = hashlib.sha256()
        received = 0
        with target.open("wb") as file:
            async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                received += len(chunk)
                if received > size:
                    raise ValueError("文件过大")
                digest.update(chunk)
                file.write(chunk)
        if received != size or digest.hexdigest() != expected:
            raise ValueError("校验失败")


async def download(target: Path, mirror: str) -> None:
    key = platform_key()
    if key not in _ASSETS:
        raise ValueError("仅支持 Windows、macOS、Linux 的 x64 和 ARM64 版本")
    if mirror != "auto" and mirror not in MIRRORS:
        raise ValueError("下载源不存在")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix="magpie-", suffix=".part")
    os.close(fd)
    part = Path(temp)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=8), follow_redirects=True, max_redirects=6,
            headers={"Accept-Encoding": "identity"},
        ) as client:
            for source in (MIRRORS if mirror == "auto" else [mirror]):
                url = f"{MIRRORS[source][1]}{_RELEASE}/magpie-cli-{key}"
                try:
                    async with asyncio.timeout(900):
                        await _transfer(client, url, part, _ASSETS[key])
                except (httpx.HTTPError, ValueError, TimeoutError):
                    continue
                part.chmod(0o700)
                os.replace(part, target)
                return
        raise RuntimeError("下载或 SHA-256 校验失败，请检查网络或更换镜像")
    finally:
        part.unlink(missing_ok=True)
