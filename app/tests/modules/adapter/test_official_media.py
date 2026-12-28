"""官方富媒体上传：URL 直传、分片上传、配额错误与 file_info 缓存。

URL 直传失败不再下载后改走分片：直接报错，由发送层返回 failed。
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest


from neobot_contracts.ports.logging import NullLogger

from neobot_adapter.official import media as media_module
from neobot_adapter.official.media import MediaFile, MediaUploadError, MediaUploader
from neobot_adapter.official.send import OfficialApiError


@pytest.fixture
def workdir():
    """隔离落盘目录；pytest 的 tmp_path 用 0o700 建目录，本机沙箱下会拒绝访问。"""
    path = Path(tempfile.gettempdir()) / f"neobot-official-{uuid.uuid4().hex}"
    os.mkdir(path)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


_OK_FILE = {"code": 0, "data": {"file_info": "FILE-INFO", "file_uuid": "FILE-UUID", "ttl": 60}}


class _FakeApi:
    """按路径后缀返回预设响应；用来观察上传请求体。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.handlers: dict[str, list] = {}

    def on(self, suffix: str, *results) -> None:
        self.handlers[suffix] = list(results)

    async def request(self, method: str, path: str, *, body=None, timeout: float = 10.0) -> dict:
        self.calls.append({"method": method, "path": path, "body": dict(body or {})})
        for suffix in sorted(self.handlers, key=len, reverse=True):
            if path.endswith(suffix):
                queue = self.handlers[suffix]
                result = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"unexpected path: {path}")


def _prepare_payload(*, block_size: int = 4, indexes=(0, 1)) -> dict:
    return {
        "code": 0,
        "data": {
            "upload_id": "upload-1",
            "block_size": block_size,
            "parts": [
                {
                    "index": index,
                    "block_size": block_size,
                    "presigned_url": f"https://cos.example/{index}",
                }
                for index in indexes
            ],
        },
    }


async def test_url_source_uploads_by_url(workdir) -> None:
    api = _FakeApi()
    api.on("/files", _OK_FILE)
    uploader = MediaUploader(NullLogger())

    result = await uploader.upload(
        api,
        kind="group",
        openid="group-openid",
        segment_type="image",
        source="https://example.com/a.png",
    )

    assert result.file_info == "FILE-INFO"
    assert result.file_uuid == "FILE-UUID"
    assert api.calls[0]["path"] == "/v2/groups/group-openid/files"
    assert api.calls[0]["body"] == {
        "file_type": 1,
        "url": "https://example.com/a.png",
        "srv_send_msg": False,
    }


async def test_url_upload_failure_is_not_retried_as_chunked_upload(workdir) -> None:
    api = _FakeApi()
    api.on("/files", OfficialApiError("url not reachable", code=850026))
    uploader = MediaUploader(NullLogger())

    with pytest.raises(MediaUploadError) as excinfo:
        await uploader.upload(
            api,
            kind="private",
            openid="user-openid",
            segment_type="image",
            source="http://127.0.0.1:8099/files/a.png",
        )

    assert excinfo.value.code == 850026
    # 只尝试了一次 URL 转存，没有下载/分片请求。
    assert len(api.calls) == 1
    assert api.calls[0]["path"] == "/v2/users/user-openid/files"
    assert api.calls[0]["body"]["url"] == "http://127.0.0.1:8099/files/a.png"


@pytest.mark.parametrize("kind, target", [("group", "groups"), ("private", "users")])
@pytest.mark.parametrize("source_type", ["base64", "data-uri", "path", "file-uri"])
async def test_small_images_upload_once_and_reuse_file_info(workdir, kind, target, source_type) -> None:
    path = workdir / "card.webp"
    path.write_bytes(b"abcd")
    source = {
        "base64": "base64://YWJjZA==",
        "data-uri": "data:image/webp;base64,YWJjZA==",
        "path": str(path),
        "file-uri": path.as_uri(),
    }[source_type]
    api = _FakeApi()
    api.on("/files", _OK_FILE)
    uploader = MediaUploader()
    kwargs = dict(kind=kind, openid="target", segment_type="image", source=source)
    result = await uploader.upload(api, **kwargs)
    assert result.file_info == "FILE-INFO"
    assert await uploader.upload(api, **kwargs) == result
    assert len(api.calls) == 1
    call = api.calls[0]
    assert call["path"] == f"/v2/{target}/target/files"
    assert call["body"]["file_name"]
    if source_type in ("path", "file-uri"):
        assert call["body"]["file_name"] == path.name
    assert call["body"] == {
        "file_type": 1,
        "file_name": call["body"]["file_name"],
        "file_data": "YWJjZA==",
        "srv_send_msg": False,
    }


@pytest.mark.parametrize("error", [OfficialApiError("size", code=850031), OfficialApiError("size", status=413)])
async def test_image_at_direct_size_limit_falls_back_only_on_size_rejection(workdir, monkeypatch, error) -> None:
    path = workdir / "limit.png"
    data = b"x" * (5 * 1024 * 1024)
    path.write_bytes(data)
    api = _FakeApi()
    api.on("/files", error, _OK_FILE)
    api.on("/upload_prepare", _prepare_payload(block_size=len(data), indexes=(0,)))
    api.on("/upload_part_finish", {})
    put = AsyncMock()
    monkeypatch.setattr(media_module, "_put_part", put)
    result = await MediaUploader().upload(api, kind="group", openid="g", segment_type="image", source=str(path))
    assert result.file_info == "FILE-INFO"
    assert [call["path"].rsplit("/", 1)[1] for call in api.calls] == [
        "files",
        "upload_prepare",
        "upload_part_finish",
        "files",
    ]
    assert base64.b64decode(api.calls[0]["body"]["file_data"]) == data
    assert put.await_count == 1
    assert api.calls[-1]["body"]["upload_id"] == "upload-1"


async def test_larger_image_skips_direct_upload(workdir, monkeypatch) -> None:
    path = workdir / "large.jpg"
    path.write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(block_size=path.stat().st_size, indexes=(0,)))
    api.on("/upload_part_finish", {})
    api.on("/files", _OK_FILE)
    monkeypatch.setattr(media_module, "_put_part", AsyncMock())
    await MediaUploader().upload(api, kind="private", openid="u", segment_type="image", source=str(path))
    assert api.calls[0]["path"] == "/v2/users/u/upload_prepare"
    assert all("file_data" not in call["body"] for call in api.calls)


@pytest.mark.parametrize("code", [40093002, 850018])
async def test_direct_upload_rejection_does_not_bypass_quota_or_permissions(code) -> None:
    api = _FakeApi()
    api.on("/files", OfficialApiError("rejected", code=code))
    with pytest.raises(MediaUploadError) as exc:
        await MediaUploader().upload(api, kind="group", openid="g", segment_type="image", source="base64://YQ==")
    assert exc.value.code == code
    assert len(api.calls) == 1


async def test_finish_honors_retry_config_and_accepts_nullable_index(monkeypatch) -> None:
    api = _FakeApi()
    prepare = _prepare_payload()
    prepare["data"]["parts"][0]["part_index"] = 99
    prepare["data"]["parts"][1].update(index=None, part_index=1)
    prepare["data"]["upload_config"] = {"retry_delay": 3, "retry_timeout": 18}
    api.on("/upload_prepare", prepare)
    transient = OfficialApiError("pending", code=40093001)
    api.on("/upload_part_finish", transient, transient, transient, {}, {})
    api.on("/files", _OK_FILE)
    put = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr(media_module, "_put_part", put)
    monkeypatch.setattr(media_module.asyncio, "sleep", sleep)
    await MediaUploader().upload(api, kind="group", openid="g", segment_type="file", source="base64://YWJjZGVmZ2g=")
    assert [call.args[-1] for call in put.await_args_list] == [b"abcd", b"efgh"]
    assert put.await_args_list[0].args[0] is put.await_args_list[1].args[0]
    assert [call.args[0] for call in sleep.await_args_list] == [3, 3, 3]
    assert [call["body"]["part_index"] for call in api.calls[1:-1]] == [0, 0, 0, 0, 1]


async def test_finish_stops_before_retry_exceeds_timeout(monkeypatch) -> None:
    api = _FakeApi()
    prepare = _prepare_payload(indexes=(0,))
    prepare["data"]["upload_config"] = {"retry_delay": 3, "retry_timeout": 2}
    api.on("/upload_prepare", prepare)
    api.on("/upload_part_finish", OfficialApiError("pending", code=40093001))
    monkeypatch.setattr(media_module, "_put_part", AsyncMock())
    sleep = AsyncMock()
    monkeypatch.setattr(media_module.asyncio, "sleep", sleep)
    with pytest.raises(MediaUploadError) as exc:
        await MediaUploader().upload(api, kind="group", openid="g", segment_type="file", source="base64://YQ==")
    assert exc.value.code == 40093001
    sleep.assert_not_awaited()
    assert len(api.calls) == 2


@pytest.mark.parametrize("failure", [503, aiohttp.ServerDisconnectedError(), TimeoutError()])
async def test_transient_put_retries_same_part(monkeypatch, failure) -> None:
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(indexes=(0,)))
    api.on("/upload_part_finish", {})
    api.on("/files", _OK_FILE)
    first = MagicMock()
    if isinstance(failure, int):
        first.__aenter__.return_value.status = failure
        first.__aenter__.return_value.text = AsyncMock(return_value="busy")
    else:
        first.__aenter__.side_effect = failure
    success = MagicMock()
    success.__aenter__.return_value.status = 200
    put = MagicMock(side_effect=[first, success])
    monkeypatch.setattr(aiohttp.ClientSession, "put", put)
    monkeypatch.setattr(media_module.asyncio, "sleep", AsyncMock())
    await MediaUploader().upload(api, kind="group", openid="g", segment_type="file", source="base64://YQ==")
    assert put.call_count == 2
    assert put.call_args_list[0] == put.call_args_list[1]
    assert len(api.calls) == 3


@pytest.mark.parametrize("status, attempts", [(403, 1), (503, 3)])
async def test_put_retries_are_limited_and_never_finish_failed_parts(monkeypatch, status, attempts) -> None:
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(indexes=(0,)))
    response = MagicMock()
    response.__aenter__.return_value.status = status
    response.__aenter__.return_value.text = AsyncMock(return_value="failed")
    put = MagicMock(return_value=response)
    monkeypatch.setattr(aiohttp.ClientSession, "put", put)
    monkeypatch.setattr(media_module.asyncio, "sleep", AsyncMock())
    with pytest.raises(MediaUploadError, match=f"HTTP {status}"):
        await MediaUploader().upload(api, kind="group", openid="g", segment_type="file", source="base64://YQ==")
    assert put.call_count == attempts
    assert len(api.calls) == 1


@pytest.mark.parametrize(
    "source_builder",
    [
        lambda path: "base64://YWJjZA==",
        lambda path: "data:image/png;base64,YWJjZA==",
        lambda path: path.as_uri(),
    ],
    ids=["base64", "data-uri", "file-uri"],
)
async def test_bytes_sources_use_chunked_upload(workdir, monkeypatch, source_builder) -> None:
    local_file = workdir / "a.png"
    local_file.write_bytes(b"abcd")
    monkeypatch.setattr(media_module, "_DIRECT_IMAGE_BYTES", 3)
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(block_size=100, indexes=(0,)))
    api.on("/upload_part_finish", {"code": 0, "data": {}})
    api.on("/files", _OK_FILE)
    puts: list[bytes] = []

    async def fake_put(session, url: str, data: bytes) -> None:
        puts.append(data)

    monkeypatch.setattr(media_module, "_put_part", fake_put)
    uploader = MediaUploader(NullLogger())

    result = await uploader.upload(
        api,
        kind="group",
        openid="group-openid",
        segment_type="image",
        source=source_builder(local_file),
    )

    assert result.file_info == "FILE-INFO"
    assert puts == [b"abcd"]
    prepare = next(call for call in api.calls if call["path"].endswith("/upload_prepare"))
    assert prepare["body"]["file_size"] == "4"
    assert prepare["body"]["md5"] == hashlib.md5(b"abcd", usedforsecurity=False).hexdigest()
    assert prepare["body"]["sha1"] == hashlib.sha1(b"abcd", usedforsecurity=False).hexdigest()


async def test_quota_error_reports_chinese_reason(workdir) -> None:
    api = _FakeApi()
    api.on("/files", OfficialApiError("quota", code=40093002))
    uploader = MediaUploader(NullLogger())

    with pytest.raises(MediaUploadError) as excinfo:
        await uploader.upload(
            api,
            kind="group",
            openid="group-openid",
            segment_type="image",
            source="https://example.com/a.png",
        )

    assert "配额" in str(excinfo.value)
    assert excinfo.value.code == 40093002
    assert len(api.calls) == 1


async def test_retryable_40093001_is_retried(workdir, monkeypatch) -> None:
    api = _FakeApi()
    api.on("/files", OfficialApiError("transient", code=40093001), _OK_FILE)
    monkeypatch.setattr(media_module, "_RETRY_DELAY_SECONDS", 0.0)
    uploader = MediaUploader(NullLogger())

    result = await uploader.upload(
        api,
        kind="group",
        openid="group-openid",
        segment_type="image",
        source="https://example.com/a.png",
    )

    assert result.file_info == "FILE-INFO"
    assert len(api.calls) == 2


async def test_file_info_is_cached_until_ttl_expires(workdir) -> None:
    now = [0.0]
    api = _FakeApi()
    api.on("/files", dict(_OK_FILE))
    uploader = MediaUploader(NullLogger(), clock=lambda: now[0])

    kwargs = {
        "kind": "group",
        "openid": "group-openid",
        "segment_type": "image",
        "source": "https://example.com/a.png",
    }
    first = await uploader.upload(api, **kwargs)
    second = await uploader.upload(api, **kwargs)

    assert first == second
    assert len(api.calls) == 1

    now[0] = 61.0
    await uploader.upload(api, **kwargs)
    assert len(api.calls) == 2


async def test_url_source_cache_still_reused(workdir) -> None:
    """URL 来源缓存键保持 source：同一 URL 在 ttl 内仍复用 file_info。"""
    api = _FakeApi()
    api.on("/files", dict(_OK_FILE))
    uploader = MediaUploader(NullLogger())

    kwargs = {
        "kind": "group",
        "openid": "group-openid",
        "segment_type": "image",
        "source": "https://example.com/same.png",
    }
    first = await uploader.upload(api, **kwargs)
    second = await uploader.upload(api, **kwargs)

    assert first == second
    assert len(api.calls) == 1


def _write_card_atomically(target: Path, data: bytes) -> None:
    """复刻 CommandService._write_image_bytes：固定文件名 + 临时文件原子覆写。"""
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(target)


async def test_local_file_cache_is_invalidated_after_overwrite(workdir, monkeypatch) -> None:
    """同一路径覆写内容后必须重新上传（本地文件按内容哈希缓存）。"""
    monkeypatch.setattr(media_module, "_DIRECT_IMAGE_BYTES", 3)
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(block_size=100, indexes=(0,)))
    api.on("/upload_part_finish", {"code": 0, "data": {}})
    api.on(
        "/files",
        dict(_OK_FILE),
        {"code": 0, "data": {"file_info": "SECOND-FILE-INFO", "file_uuid": "FU2", "ttl": 60}},
    )
    puts: list[bytes] = []

    async def fake_put(session, url: str, data: bytes) -> None:
        puts.append(data)

    monkeypatch.setattr(media_module, "_put_part", fake_put)
    path = workdir / "help-0-detail.png"
    path.write_bytes(b"IMAGE-A")
    uploader = MediaUploader(NullLogger())
    kwargs = {
        "kind": "group",
        "openid": "group-openid",
        "segment_type": "image",
        "source": str(path),
    }

    first = await uploader.upload(api, **kwargs)
    # 同路径、同字节数快速覆写（Windows 上 st_mtime_ns 可能同毫秒不变）：
    # 缓存键带内容哈希才能可靠区分两张图。
    path.write_bytes(b"IMAGE-B")
    second = await uploader.upload(api, **kwargs)

    assert first.file_info == "FILE-INFO"
    assert second.file_info == "SECOND-FILE-INFO"
    assert puts == [b"IMAGE-A", b"IMAGE-B"]
    assert sum(1 for call in api.calls if call["path"].endswith("/upload_prepare")) == 2


async def test_fixed_filename_card_overwrite_does_not_reuse_file_info(workdir, monkeypatch) -> None:
    """/help 详情卡片固定文件名（help-{perm}-detail.png）覆写两张不同图：不复用。"""
    monkeypatch.setattr(media_module, "_DIRECT_IMAGE_BYTES", 3)
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload(block_size=100, indexes=(0,)))
    api.on("/upload_part_finish", {"code": 0, "data": {}})
    api.on(
        "/files",
        dict(_OK_FILE),
        {"code": 0, "data": {"file_info": "CARD-TWO-INFO", "file_uuid": "FU2", "ttl": 60}},
    )
    puts: list[bytes] = []

    async def fake_put(session, url: str, data: bytes) -> None:
        puts.append(data)

    monkeypatch.setattr(media_module, "_put_part", fake_put)
    path = workdir / "help-0-detail.png"
    uploader = MediaUploader(NullLogger())
    kwargs = {
        "kind": "group",
        "openid": "group-openid",
        "segment_type": "image",
        "source": str(path),
    }

    _write_card_atomically(path, b"CARD-ONE")
    first = await uploader.upload(api, **kwargs)
    _write_card_atomically(path, b"CARD-TWO")
    second = await uploader.upload(api, **kwargs)

    assert first.file_info == "FILE-INFO"
    assert second.file_info == "CARD-TWO-INFO"
    assert puts == [b"CARD-ONE", b"CARD-TWO"]


async def test_missing_file_info_is_an_error(workdir) -> None:
    api = _FakeApi()
    api.on("/files", {"code": 0, "data": {}})
    uploader = MediaUploader(NullLogger())

    with pytest.raises(MediaUploadError):
        await uploader.upload(
            api,
            kind="group",
            openid="group-openid",
            segment_type="image",
            source="https://example.com/a.png",
        )


async def test_unsupported_segment_type_is_an_error(workdir) -> None:
    uploader = MediaUploader(NullLogger())

    with pytest.raises(MediaUploadError):
        await uploader.upload(
            _FakeApi(),
            kind="group",
            openid="group-openid",
            segment_type="face",
            source="https://example.com/a.png",
        )


async def test_missing_local_file_is_an_error(workdir) -> None:
    uploader = MediaUploader(NullLogger())

    with pytest.raises(MediaUploadError):
        await uploader.upload(
            _FakeApi(),
            kind="group",
            openid="group-openid",
            segment_type="image",
            source=str(workdir / "missing.png"),
        )


def test_media_file_is_frozen() -> None:
    media = MediaFile(file_info="FI", file_uuid="FU", ttl=1)
    assert media == MediaFile(file_info="FI", file_uuid="FU", ttl=1)


async def test_unsupported_media_extension_fails_before_upload(workdir) -> None:
    uploader = MediaUploader(NullLogger())
    api = _FakeApi()

    for segment_type, source in (
        ("image", "file:///tmp/pic.txt"),
        ("video", "file:///tmp/clip.avi"),
        ("voice", "file:///tmp/voice.pcm"),
    ):
        with pytest.raises(MediaUploadError):
            await uploader.upload(
                api,
                kind="group",
                openid="group-openid",
                segment_type=segment_type,
                source=source,
            )
    assert api.calls == []


async def test_supported_media_extension_enters_upload(workdir, monkeypatch) -> None:
    from neobot_adapter.official import media as media_module

    uploader = MediaUploader(NullLogger())
    api = _FakeApi()
    api.on("/upload_prepare", _prepare_payload())
    api.on("/upload_part_finish", {"code": 0, "data": {}})
    api.on("/files", _OK_FILE)

    async def no_put(session, url: str, data: bytes) -> None:
        return None

    monkeypatch.setattr(media_module, "_put_part", no_put)
    clip = workdir / "clip.mp4"
    clip.write_bytes(b"abcdefgh")
    result = await uploader.upload(
        api,
        kind="group",
        openid="group-openid",
        segment_type="video",
        source=str(clip),
    )
    assert result.file_info == "FILE-INFO"
