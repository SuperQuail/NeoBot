"""magpie 本地网关集成：模型目录读取、``@magpie`` 凭据解析与「是否 Magpie 条目」判据。"""

from __future__ import annotations

from neobot_app.magpie.catalog import (
    DEFAULT_GATEWAY_URL,
    fetch_catalog,
    register_manager,
    resolve_gateway,
    resolve_manager,
)
from neobot_app.magpie.credentials import (
    MAGPIE_API_KEY_MARK,
    MAGPIE_BASE_URL,
    MAGPIE_CALLER_PREFIX,
    MAGPIE_PROVIDER,
    MagpieCredentialError,
    is_loopback_url,
    is_magpie_marker,
    magpie_caller,
    resolve_gateway_credentials,
)
from neobot_app.magpie.entry import (
    MAGPIE_GATEWAY_PORT,
    is_magpie_base_url,
    is_magpie_entry,
    is_magpie_provider,
    is_magpie_provider_name,
    normalize_provider,
)

__all__ = [
    "DEFAULT_GATEWAY_URL",
    "MAGPIE_API_KEY_MARK",
    "MAGPIE_BASE_URL",
    "MAGPIE_CALLER_PREFIX",
    "MAGPIE_GATEWAY_PORT",
    "MAGPIE_PROVIDER",
    "MagpieCredentialError",
    "fetch_catalog",
    "is_loopback_url",
    "is_magpie_base_url",
    "is_magpie_entry",
    "is_magpie_marker",
    "is_magpie_provider",
    "is_magpie_provider_name",
    "magpie_caller",
    "normalize_provider",
    "register_manager",
    "resolve_gateway",
    "resolve_gateway_credentials",
    "resolve_manager",
]
