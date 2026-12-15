"""magpie 本地网关：模型目录读取与 ``@magpie`` 凭据解析。"""

from __future__ import annotations

import asyncio

import pytest

from neobot_app.magpie import catalog, credentials


class _FakeManager:
    def __init__(self, gateway_url: str, gateway_key: str) -> None:
        self.gateway_url = gateway_url
        self.gateway_key = gateway_key


class _FakeResponse:
    def __init__(self, status_code: int, payload=None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    """按 URL 返回预置响应，并记录所有请求路径。"""

    def __init__(self, routes: dict[str, _FakeResponse]) -> None:
        self._routes = routes
        self.requested: list[str] = []

    async def get(self, url: str, headers=None):
        self.requested.append(url)
        for suffix, response in self._routes.items():
            if url.endswith(suffix):
                return response
        return _FakeResponse(404)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _reset_manager():
    catalog.register_manager(None)
    yield
    catalog.register_manager(None)


def _patch_client(monkeypatch, routes):
    client = _FakeClient(routes)

    def _factory(*args, **kwargs):
        return client

    monkeypatch.setattr(catalog.httpx, "AsyncClient", _factory)
    return client


def test_register_manager_accepts_none() -> None:
    catalog.register_manager(None)
    assert catalog.resolve_gateway() == (catalog.DEFAULT_GATEWAY_URL, None)


def test_default_gateway_url() -> None:
    assert catalog.DEFAULT_GATEWAY_URL == "http://127.0.0.1:9983/v1"


def test_fetch_catalog_reads_provider_and_display_name(monkeypatch) -> None:
    manager = _FakeManager("http://127.0.0.1:9983/v1", "gw-secret")
    client = _patch_client(
        monkeypatch,
        {
            "/api/hello": _FakeResponse(200, {"name": "magpie", "version": "1.0"}),
            "/models": _FakeResponse(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": "deepseek/deepseek-chat", "display_name": "深度求索",
                         "owned_by": "deepseek", "context_window": 1048576},
                        {"id": "group/daily-coding", "display_name": "日常",
                         "owned_by": "magpie"},
                        {"id": "group/daily-coding", "display_name": "重复", "owned_by": "x"},
                        {"id": "", "display_name": "空"},
                        "不是字典",
                    ],
                },
            ),
        },
    )

    result = asyncio.run(catalog.fetch_catalog(manager))

    assert result["error"] == ""
    assert result["models"] == [
        {
            "id": "deepseek/deepseek-chat",
            "name": "深度求索",
            "provider": "deepseek",
            "context_window": 1048576,
        },
        {
            "id": "group/daily-coding",
            "name": "日常",
            "provider": "magpie",
            "context_window": 0,
        },
    ]
    # /api/hello 在网关根上，不在 /v1 下面
    assert client.requested[0] == "http://127.0.0.1:9983/api/hello"
    assert client.requested[1] == "http://127.0.0.1:9983/v1/models"


def test_fetch_catalog_never_requests_when_gateway_absent(monkeypatch) -> None:
    client = _patch_client(monkeypatch, {})

    result = asyncio.run(catalog.fetch_catalog(_FakeManager("http://127.0.0.1:9983/v1", "")))

    assert result["models"] == []
    assert "未启动" in result["error"]
    # 只探了一次 /api/hello，没有贸然请求 /v1/models
    assert client.requested == ["http://127.0.0.1:9983/api/hello"]


def test_fetch_catalog_rejects_non_magpie_service(monkeypatch) -> None:
    manager = _FakeManager("http://127.0.0.1:9983/v1", "k")
    client = _patch_client(
        monkeypatch, {"/api/hello": _FakeResponse(200, {"name": "some-other-service"})}
    )

    result = asyncio.run(catalog.fetch_catalog(manager))

    assert result["models"] == []
    assert "不是 magpie" in result["error"]
    assert client.requested == ["http://127.0.0.1:9983/api/hello"]


def test_fetch_catalog_refuses_non_loopback(monkeypatch) -> None:
    client = _patch_client(monkeypatch, {})

    result = asyncio.run(
        catalog.fetch_catalog(_FakeManager("http://10.0.0.5:9983/v1", "gw-secret"))
    )

    assert result["models"] == []
    assert "回环" in result["error"]
    assert client.requested == []


def test_fetch_catalog_reports_http_error(monkeypatch) -> None:
    manager = _FakeManager("http://127.0.0.1:9983/v1", "k")
    _patch_client(
        monkeypatch,
        {"/api/hello": _FakeResponse(200, {"name": "magpie"}), "/models": _FakeResponse(401)},
    )

    result = asyncio.run(catalog.fetch_catalog(manager))

    assert result["models"] == []
    assert "401" in result["error"]


def test_provider_saved_entry_resolves_to_gateway_credentials(monkeypatch) -> None:
    catalog.register_manager(_FakeManager("http://127.0.0.1:9983/v1", "gw-secret"))

    from neobot_app.config.schemas.env import EnvConfig

    platform = EnvConfig.get_api_platform_config("magpie")

    assert platform.url == "http://127.0.0.1:9983/v1"
    assert platform.api_key == "gw-secret"


def test_provider_without_gateway_is_unconfigured(monkeypatch) -> None:
    from neobot_app.config.schemas.env import EnvConfig

    platform = EnvConfig.get_api_platform_config("magpie")

    assert not platform.is_configured


def test_resolve_credentials_requires_matching_loopback(monkeypatch) -> None:
    gateway = "http://127.0.0.1:9983/v1"

    assert credentials.resolve_gateway_credentials(
        api_key="@magpie", base_url=gateway + "/", gateway_url=gateway, gateway_key="k"
    ) == (gateway, "k")

    for base_url in ("http://10.0.0.5:9983/v1", "https://proxy.example.com/v1"):
        with pytest.raises(credentials.MagpieCredentialError):
            credentials.resolve_gateway_credentials(
                api_key="@magpie", base_url=base_url, gateway_url=gateway, gateway_key="k"
            )

    with pytest.raises(credentials.MagpieCredentialError):
        credentials.resolve_gateway_credentials(
            api_key="sk-real", base_url=gateway, gateway_url=gateway, gateway_key="k"
        )

    with pytest.raises(credentials.MagpieCredentialError):
        credentials.resolve_gateway_credentials(
            api_key="@magpie", base_url=gateway, gateway_url=gateway, gateway_key=""
        )


@pytest.mark.parametrize("model_type", ["chat", "reasoning", "vision", "other"])
def test_magpie_takes_over_every_chat_like_type(model_type) -> None:
    """除生图/TTS 外，magpie 供应商与原生供应商走同一套参数解析。"""
    from types import SimpleNamespace

    from neobot_app.config.loader.manager import _resolve_model_reasoning_effort

    effort, _format = _resolve_model_reasoning_effort(
        SimpleNamespace(reasoning_effort="high"),
        key="gw-model",
        provider_name="magpie",
        model_type=model_type,
    )

    assert effort == "high"


@pytest.mark.parametrize("model_type", ["image", "tts"])
def test_magpie_image_and_tts_still_ignore_reasoning_effort(model_type) -> None:
    """生图/TTS 由网关托管后仍无推理强度概念。"""
    from types import SimpleNamespace

    from neobot_app.config.loader.manager import _resolve_model_reasoning_effort

    effort, _format = _resolve_model_reasoning_effort(
        SimpleNamespace(reasoning_effort="high"),
        key="native-media",
        provider_name="magpie",
        model_type=model_type,
    )

    assert effort is None


def test_non_magpie_providers_unchanged(monkeypatch) -> None:
    monkeypatch.setenv("DeepSeek_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DeepSeek_APIKey", "sk-test")

    from neobot_app.config.schemas.env import EnvConfig

    platform = EnvConfig.get_api_platform_config("DeepSeek")

    assert platform.url == "https://api.deepseek.com"
    assert platform.api_key == "sk-test"
