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
        return responses[url]

    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=transport, **kwargs))
    return responses, requested


@pytest.mark.parametrize(
    ("mirror", "destination", "expected_requests"),
    [
        ("auto", _OFFICIAL, [_OFFICIAL]),
        ("auto", _GHPROXY, [_OFFICIAL, _GHFAST, _GHPROXY]),
        ("ghproxy", _GHPROXY, [_GHPROXY]),
    ],
    ids=["official", "auto-fallback", "explicit-mirror"],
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
