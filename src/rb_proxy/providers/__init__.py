"""External proxy vendor adapters and health checker."""

from __future__ import annotations

import importlib
from typing import Any

from ..core.errors import InvalidArguments
from .base import Health, Provider, Quota, all_providers
from .mobileproxy import MobileProxyProvider
from .proxy6 import Proxy6Provider
from .proxy_base import ProxyProvider
from .shadowproxy import ShadowProxyProvider

__all__ = [
    "PROVIDER_CLASSES",
    "Health",
    "MobileProxyProvider",
    "Provider",
    "Proxy6Provider",
    "ProxyProvider",
    "Quota",
    "ShadowProxyProvider",
    "all_providers",
    "get_provider",
]

PROVIDER_CLASSES: dict[str, type[ProxyProvider]] = {
    "proxy6": Proxy6Provider,
    "mobileproxy": MobileProxyProvider,
    "shadowproxy": ShadowProxyProvider,
}


def get_provider(name: str, *, api_key: str | None = None, transport: Any = None) -> ProxyProvider:
    """Instantiate a registered vendor provider by name."""
    key = name.strip().lower()
    cls = PROVIDER_CLASSES.get(key)
    if cls is None:
        known = ", ".join(sorted(PROVIDER_CLASSES))
        raise InvalidArguments(f"Unknown proxy provider {name!r}. Available: {known}.")
    return cls(api_key=api_key, transport=transport)


def __getattr__(name: str) -> Any:
    if name == "HttpProvider":
        return importlib.import_module(f"{__name__}.http").HttpProvider
    raise AttributeError(name)
