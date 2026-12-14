"""magpie 本地网关集成：模型目录读取与 ``@magpie`` 凭据解析。"""

from __future__ import annotations

from neobot_app.magpie.catalog import (
    DEFAULT_GATEWAY_URL,
    fetch_catalog,
    register_manager,
    resolve_gateway,
)
from neobot_app.magpie.credentials import (
    MAGPIE_API_KEY_MARK,
    MAGPIE_BASE_URL,
    MAGPIE_PROVIDER,
    MagpieCredentialError,
    is_loopback_url,
    is_magpie_marker,
    resolve_gateway_credentials,
)

__all__ = [
    "DEFAULT_GATEWAY_URL",
    "MAGPIE_API_KEY_MARK",
    "MAGPIE_BASE_URL",
    "MAGPIE_PROVIDER",
    "MagpieCredentialError",
    "fetch_catalog",
    "is_loopback_url",
    "is_magpie_marker",
    "register_manager",
    "resolve_gateway",
    "resolve_gateway_credentials",
]
