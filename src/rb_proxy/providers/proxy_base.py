"""Abstract base class for proxy vendor providers with explicit capability declarations."""

from __future__ import annotations

from typing import Any, ClassVar

from ..core.errors import AuthRequired, InvalidArguments
from ..core.models import (
    BalanceInfo,
    IpVersion,
    LocationInfo,
    PriceQuote,
    ProxyCategory,
    ProxyExclusivity,
    ProxyItem,
)
from .checker import trigger_change_ip_urls
from .http import HttpProvider

__all__ = ["ProxyProvider"]


class ProxyProvider(HttpProvider):
    """Unified contract for proxy vendor APIs.

    Concrete subclasses declare `capabilities` and implement the operations supported by the vendor.
    Unsupported operations raise `InvalidArguments` with a clear message naming the provider.
    """

    abstract: ClassVar[bool] = True
    required: ClassVar[bool] = False
    capabilities: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, *, api_key: str | None = None, transport: Any = None) -> None:
        self._api_key_override = api_key
        if transport is not None:
            self.transport = transport

    def require_api_key(self) -> str:
        if self._api_key_override:
            return self._api_key_override
        cred = self.credential() or {}
        key = (cred.get("api_key") or "").strip()
        if not key:
            raise AuthRequired(self.name)
        return key

    def _unsupported(self, op: str) -> Any:
        raise InvalidArguments(f"Provider '{self.name}' does not support '{op}'.")

    def balance(self) -> BalanceInfo:
        return self._unsupported("balance")

    def list_proxies(self) -> list[ProxyItem]:
        return self._unsupported("list")

    def list_locations(self, *, country: str | None = None, only_available: bool = True) -> list[LocationInfo]:
        return self._unsupported("locations")

    def quote(
        self,
        *,
        category: ProxyCategory = "datacenter",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "ru",
        period_days: int = 30,
        count: int = 1,
    ) -> PriceQuote:
        return self._unsupported("quote")

    def buy(
        self,
        *,
        category: ProxyCategory = "datacenter",
        exclusivity: ProxyExclusivity = "dedicated",
        ip_version: IpVersion = "ipv4",
        country: str = "ru",
        period_days: int = 30,
        count: int = 1,
        protocol: str = "socks5",
        **kwargs: Any,
    ) -> list[ProxyItem]:
        return self._unsupported("buy")

    def prolong(self, external_ids: list[str], period_days: int) -> dict[str, Any]:
        return self._unsupported("prolong")

    def rotate_ip(self, item: ProxyItem) -> dict[str, Any]:
        """Default IP rotation using the proxy's `change_ip_urls` (works for `by_link` proxies)."""
        if item.change_ip_urls:
            return trigger_change_ip_urls(item.change_ip_urls, transport=self.transport)
        return self._unsupported("rotate_ip")

    def switch_endpoint(
        self,
        item: ProxyItem,
        *,
        country: str | None = None,
        city: str | None = None,
        operator: str | None = None,
        geo_id: str | None = None,
        equipment_id: str | None = None,
        blacklist_current: bool = False,
        check_after: bool = True,
    ) -> dict[str, Any]:
        return self._unsupported("switch_endpoint")

    def update_proxy(
        self,
        item: ProxyItem,
        *,
        protocol: str | None = None,
        auto_renew: bool | None = None,
        rotation_minutes: int | None = None,
        ip_whitelist: list[str] | None = None,
        comment: str | None = None,
    ) -> dict[str, Any]:
        return self._unsupported("update_proxy")

    def rotate_credentials(
        self,
        item: ProxyItem,
        *,
        username: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        return self._unsupported("rotate_credentials")

    def reboot(self, item: ProxyItem) -> dict[str, Any]:
        return self._unsupported("reboot")
