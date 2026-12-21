"""Offline tests for Magpie release installation and process management."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, call

import httpx
import pytest

from neobot_app.magpie import manager as manager_module
from neobot_app.magpie import releases
from neobot_app.magpie.manager import MagpieManager

_PAYLOAD = b"magpie release fixture"
_OFFICIAL = (
    "https://github.com/yetone/magpie-releases/releases/download/"
    f"v{releases.VERSION}/magpie-cli-linux-amd64"
)
_GHFAST = f"https://ghfast.top/{_OFFICIAL}"
_GHPROXY = f"https://gh-proxy.com/{_OFFICIAL}"
_ALL_MIRROR_URLS = [f"{prefix}{_OFFICIAL}" for _, prefix in releases.MIRRORS.values()]
_HELLO = "http://127.0.0.1:9983/api/hello"


@pytest.fixture(autouse=True)
def pinned_asset(monkeypatch):
    key = "linux-amd64"
    monkeypatch.setattr(releases, "platform_key", lambda: key)
    monkeypatch.setitem(releases._ASSETS, key, (len(_PAYLOAD), hashlib.sha256(_PAYLOAD).hexdigest()))


@pytest.fixture(autouse=True)
def mock_http(monkeypatch):
    responses: dict[str, httpx.Response] = {}
    requested: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        url = str(request.url)
        requested.append(url)
        assert url in responses, f"Unexpected HTTP request: {url}"
        response = responses[url]
        return response(request) if callable(response) else response

    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=transport, **kwargs))
    return responses, requested


@pytest.mark.parametrize(
    ("mirror", "destination", "expected_requests"),
    [
        ("auto", _GHPROXY, [_GHPROXY]),
        ("auto", _OFFICIAL, _ALL_MIRROR_URLS),
        ("ghproxy", _GHPROXY, [_GHPROXY]),
    ],
    ids=["auto-first", "auto-fallback-official", "explicit-mirror"],
)
def test_install_downloads_verified_release(tmp_path, mock_http, mirror, destination, expected_requests):
    manager = MagpieManager(tmp_path)
    responses, requested = mock_http
    for url in expected_requests[:-1]:
        responses[url] = httpx.Response(503)
    responses[destination] = httpx.Response(200, content=_PAYLOAD)

    status = asyncio.run(manager.install(mirror))

    assert requested == expected_requests
    assert status["installed"] is True
    assert status["version"] == releases.VERSION
    assert status["error"] == ""
    assert manager.binary.read_bytes() == _PAYLOAD
    assert releases.verified(manager.binary)
    assert not list(manager.root.glob("*.part"))


def test_install_bad_digest_preserves_previous_binary(tmp_path, mock_http):
    manager = MagpieManager(tmp_path)
    manager.root.mkdir()
    previous = b"previous installed release"
    manager.binary.write_bytes(previous)
    responses, requested = mock_http
    # Keep the expected length so that this fails on SHA-256, not size.
    responses[_GHFAST] = httpx.Response(200, content=b"!" + _PAYLOAD[1:])

    status = asyncio.run(manager.install("ghfast"))

    assert requested == [_GHFAST]
    assert status["installed"] is True
    assert "SHA-256" in status["error"]
    assert manager.binary.read_bytes() == previous
    assert not list(manager.root.glob("*.part"))


def test_download_sends_stable_user_agent(tmp_path, mock_http):
    manager = MagpieManager(tmp_path)
    responses, _ = mock_http
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("user-agent", ""))
        return httpx.Response(200, content=_PAYLOAD)

    responses[_GHFAST] = respond
    status = asyncio.run(manager.install("ghfast"))

    assert status["installed"] is True
    assert seen and all(seen), seen
    assert all("httpx" not in value.lower() for value in seen)


def test_download_reports_progress_for_mirror(tmp_path, mock_http):
    manager = MagpieManager(tmp_path)
    responses, _ = mock_http
    responses[_GHFAST] = httpx.Response(200, content=_PAYLOAD)
    events: list[dict] = []

    asyncio.run(releases.download(manager.binary, "ghfast", on_progress=events.append))

    assert events[0]["phase"] == "connecting"
    assert events[0]["mirror"] == "ghfast"
    assert events[0]["attempt"] == 1 and events[0]["attempts"] == 1
    assert events[0]["total"] == len(_PAYLOAD)
    downloading = [item for item in events if item["phase"] == "downloading"]
    assert downloading[-1]["downloaded"] == len(_PAYLOAD)
    assert downloading[-1]["percent"] == 100.0
    assert events[-1]["phase"] == "verifying"
    assert events[-1]["downloaded"] == len(_PAYLOAD)


def test_auto_progress_tracks_mirror_attempts(tmp_path, mock_http):
    manager = MagpieManager(tmp_path)
    responses, _ = mock_http
    responses[_GHPROXY] = httpx.Response(503)
    responses[_GHFAST] = httpx.Response(200, content=_PAYLOAD)
    events: list[dict] = []

    asyncio.run(releases.download(manager.binary, "auto", on_progress=events.append))

    connecting = [item for item in events if item["phase"] == "connecting"]
    total = len(releases.MIRRORS)
    assert [(item["mirror"], item["attempt"], item["attempts"]) for item in connecting] == [
        ("ghproxy", 1, total),
        ("ghfast", 2, total),
    ]


def test_download_uses_parallel_ranges_and_reassembles(tmp_path, mock_http, monkeypatch):
    payload = bytes(range(256)) * (4 * 1024 * 1024 // 256)
    key = "linux-amd64"
    monkeypatch.setattr(releases, "platform_key", lambda: key)
    monkeypatch.setitem(
        releases._ASSETS,
        key,
        (len(payload), hashlib.sha256(payload).hexdigest()),
    )
    ranges: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range")
        assert header is not None, str(request.url)
        ranges.append((str(request.url), header))
        bounds = header.removeprefix("bytes=")
        start_text, end_text = bounds.split("-", 1)
        start, end = int(start_text), int(end_text)
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
        )

    responses, _ = mock_http
    responses[_GHFAST] = respond
    manager = MagpieManager(tmp_path)
    events: list[dict] = []

    asyncio.run(releases.download(manager.binary, "ghfast", on_progress=events.append))

    assert len(ranges) == releases.DOWNLOAD_PARALLELISM
    assert all(url == _GHFAST for url, _ in ranges)
    assert manager.binary.read_bytes() == payload
    assert events[-1]["phase"] == "verifying"
    assert events[-1]["percent"] == 100.0
    assert events[-1]["downloaded"] == len(payload)


def test_install_cancel_clears_progress(tmp_path, monkeypatch):
    manager = MagpieManager(tmp_path)
    started = asyncio.Event()

    async def fake_download(target, mirror, on_progress=None):
        on_progress({"phase": "downloading", "mirror": "ghfast", "percent": 10.0})
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(releases, "download", fake_download)

    async def exercise() -> None:
        task = asyncio.create_task(manager.install("ghfast"))
        await started.wait()
        assert (await manager.status())["download"]["percent"] == 10.0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        state = await manager.status()
        assert state["busy"] is False
        assert state["download"] is None

    asyncio.run(exercise())


def test_install_exposes_download_progress_until_finished(tmp_path, monkeypatch):
    manager = MagpieManager(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_download(target, mirror, on_progress=None):
        assert mirror == "ghfast" and on_progress is not None
        on_progress(
            {
                "phase": "downloading",
                "mirror": "ghfast",
                "mirror_label": releases.MIRRORS["ghfast"][0],
                "attempt": 1,
                "attempts": 1,
                "downloaded": 425,
                "total": 1000,
                "percent": 42.5,
                "speed_bps": 128.0,
            }
        )
        started.set()
        await release.wait()

    monkeypatch.setattr(releases, "download", fake_download)

    async def exercise() -> None:
        task = asyncio.create_task(manager.install("ghfast"))
        await started.wait()
        status = await manager.status()
        assert status["busy"] is True
        assert status["download"]["percent"] == 42.5
        assert status["download"]["downloaded"] == 425
        release.set()
        await task
        done = await manager.status()
        assert done["busy"] is False
        assert done["download"] is None

    asyncio.run(exercise())


@pytest.fixture
def mock_process_io(monkeypatch):
    probe = MagicMock()
    probe.__enter__.return_value = probe
    socket_factory = Mock(return_value=probe)
    spawn = AsyncMock(side_effect=AssertionError("Unexpected Magpie subprocess"))
    monkeypatch.setattr(manager_module, "socket", Mock(socket=socket_factory))
    monkeypatch.setattr(manager_module.asyncio, "create_subprocess_exec", spawn)
    return socket_factory, probe.bind, spawn


def _write_verified_binary(manager: MagpieManager) -> None:
    manager.root.mkdir()
    manager.binary.write_bytes(_PAYLOAD)


def _fake_process() -> Mock:
    process = Mock(returncode=None, wait=AsyncMock(return_value=0))

    def terminate() -> None:
        process.returncode = 0

    process.terminate.side_effect = terminate
    return process


@pytest.mark.parametrize("occupied_port", [9982, 9983])
def test_start_rejects_occupied_port(tmp_path, mock_process_io, occupied_port):
    manager = MagpieManager(tmp_path)
    _write_verified_binary(manager)
    _, bind, spawn = mock_process_io

    def reject_occupied(address: tuple[str, int]) -> None:
        if address[1] == occupied_port:
            raise OSError("port already in use")

    bind.side_effect = reject_occupied
    status = asyncio.run(manager.start())

    assert status["web_port"] == 9982
    assert status["running"] is False
    assert str(occupied_port) in status["error"]
    assert bind.call_args_list == [call(("127.0.0.1", port)) for port in range(9982, occupied_port + 1)]
    spawn.assert_not_called()
    assert not (manager.root / "autostart").exists()


def test_start_rejects_gateway_as_web_port(tmp_path, mock_process_io):
    manager = MagpieManager(tmp_path, web_port=9983)
    _write_verified_binary(manager)
    socket_factory, _, spawn = mock_process_io

    status = asyncio.run(manager.start())

    assert status["running"] is False
    assert "9983" in status["error"]
    socket_factory.assert_not_called()
    spawn.assert_not_called()
    assert not (manager.root / "autostart").exists()


class _FakeKillJob:
    instances: list[_FakeKillJob] = []

    def __init__(self) -> None:
        self.created = False
        self.assigned: list[int] = []
        self.closed = False
        _FakeKillJob.instances.append(self)

    def create(self) -> bool:
        self.created = True
        return True

    def assign(self, pid: int) -> bool:
        self.assigned.append(pid)
        return True

    def close(self) -> None:
        self.closed = True


def test_start_assigns_child_to_kill_on_close_job(tmp_path, mock_http, mock_process_io, monkeypatch):
    web_port = 12084
    web_base = f"http://127.0.0.1:{web_port}/"
    manager = MagpieManager(tmp_path, web_port=web_port)
    _write_verified_binary(manager)
    responses, _ = mock_http
    responses[_HELLO] = httpx.Response(200, json={"name": "magpie"})
    responses[web_base] = httpx.Response(401)
    _, _, spawn = mock_process_io
    process = _fake_process()
    process.pid = 4321
    spawn.side_effect = [process]
    _FakeKillJob.instances.clear()
    monkeypatch.setattr(manager_module, "KillOnCloseJob", _FakeKillJob)

    async def exercise() -> None:
        status = await manager.start()
        assert status["running"] is True
        job = _FakeKillJob.instances[-1]
        assert job.created is True
        assert job.assigned == [4321]
        assert job.closed is False
        await manager.stop()
        assert job.closed is True

    asyncio.run(exercise())


def test_manager_start_close_restore_and_stop(tmp_path, mock_http, mock_process_io, monkeypatch):
    web_port = 12082
    web_base = f"http://127.0.0.1:{web_port}/"
    manager = MagpieManager(tmp_path, web_port=web_port)
    _write_verified_binary(manager)
    marker = manager.root / "autostart"
    responses, requested = mock_http
    responses[_HELLO] = httpx.Response(200, json={"name": "magpie"})
    responses[web_base] = httpx.Response(401)
    _, bind, spawn = mock_process_io
    first, restored = _fake_process(), _fake_process()
    spawn.side_effect = [first, restored]
    monkeypatch.setenv("OPENAI_API_KEY", "parent-only")

    async def exercise() -> None:
        await manager.restore()
        spawn.assert_not_called()
        status = await manager.start()

        assert status["running"] is True
        assert status["web_port"] == web_port
        assert status["error"] == ""
        assert manager.gateway_url == "http://127.0.0.1:9983/v1"
        assert manager.gateway_key == "magpie-neobot"
        assert marker.is_file()
        args, kwargs = spawn.await_args
        assert args == (str(manager.binary), "web", "--addr", f"127.0.0.1:{web_port}", "--no-open")
        assert kwargs["cwd"] == manager.root
        env = kwargs["env"]
        assert env["MAGPIE_ADDR"] == "127.0.0.1:9983"
        assert env["GOGC"] == "50"
        assert env["GOMEMLIMIT"] == "64MiB"
        assert "OPENAI_API_KEY" not in env
        assert Path(env["HOME"]) == manager.root / "home"
        web_key = env["MAGPIE_WEB_KEY"]
        assert web_key and web_key != manager.gateway_key
        assert manager.web_url() == f"{web_base}?k={web_key}"

        assert (await manager.start())["running"] is True
        spawn.assert_awaited_once()
        await manager.close()
        assert not manager.running
        assert marker.is_file()
        first.terminate.assert_called_once_with()
        first.wait.assert_awaited_once_with()

        restarted = MagpieManager(tmp_path, web_port=web_port)
        await restarted.restore()
        assert restarted.running
        assert spawn.await_count == 2
        stopped = await restarted.stop()
        assert stopped["running"] is False
        assert restarted.gateway_key == ""
        with pytest.raises(RuntimeError):
            restarted.web_url()
        assert not marker.exists()
        restored.terminate.assert_called_once_with()
        restored.wait.assert_awaited_once_with()

        disabled = MagpieManager(tmp_path, web_port=web_port)
        await disabled.restore()
        assert not disabled.running
        assert spawn.await_count == 2

    asyncio.run(exercise())

    assert bind.call_args_list == [call(("127.0.0.1", web_port)), call(("127.0.0.1", 9983))] * 2
    assert requested == [_HELLO, web_base] * 2

def test_latest_release_metadata_drives_upgrade_and_installed_version(tmp_path, mock_http):
    """检查更新解析 GitHub Release 资产摘要；升级下载新版本并记录实际版本。"""
    payload = b"magpie upgraded release fixture"
    digest = hashlib.sha256(payload).hexdigest()
    release_payload = {
        "tag_name": "v0.1.7000",
        "assets": [
            {
                "name": "magpie-cli-linux-amd64",
                "size": len(payload),
                "digest": f"sha256:{digest}",
            }
        ],
    }
    responses, _requested = mock_http
    responses[releases.RELEASES_LATEST_API] = httpx.Response(200, json=release_payload)

    latest = asyncio.run(releases.fetch_latest_release())
    assert latest == releases.Release("0.1.7000", len(payload), digest)
    assert releases.is_newer("0.1.7000", releases.VERSION) is True
    assert releases.is_newer(releases.VERSION, "0.1.7000") is False

    manager = MagpieManager(tmp_path)
    upgrade_url = (
        "https://ghfast.top/https://github.com/yetone/magpie-releases/releases/download/"
        "v0.1.7000/magpie-cli-linux-amd64"
    )
    responses[upgrade_url] = httpx.Response(200, content=payload)
    status = asyncio.run(manager.install("ghfast", release=latest))

    assert status["installed"] is True
    assert status["version"] == "0.1.7000"
    assert status["error"] == ""
    assert manager.installed_version() == "0.1.7000"
    assert manager.binary.read_bytes() == payload
    assert releases.verified(manager.binary, release=latest)
    assert not releases.verified(manager.binary)  # 旧锁定版本校验不应再放行新程序

    # 检查更新：本地 0.1.7000 vs 上游同版本 → 无更新；上游更高 → 可升级
    manager_check = asyncio.run(manager.check_update())
    assert manager_check == {
        "current": "0.1.7000",
        "latest": "0.1.7000",
        "update_available": False,
    }
    newer_payload = {
        "tag_name": "v0.1.7001",
        "assets": [
            {
                "name": "magpie-cli-linux-amd64",
                "size": len(payload),
                "digest": f"sha256:{digest}",
            }
        ],
    }
    responses[releases.RELEASES_LATEST_API] = httpx.Response(200, json=newer_payload)
    check = asyncio.run(manager.check_update())
    assert check["current"] == "0.1.7000"
    assert check["latest"] == "0.1.7001"
    assert check["update_available"] is True

